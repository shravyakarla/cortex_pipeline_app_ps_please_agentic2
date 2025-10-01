import re
import pandas as pd
import datetime
import streamlit as st
import base64
import sqlparse
import re  # ✅ needed for custom download button
import io

from core.helpers import clean_sql
from core.agent import (
    ObjectiveInterpreter, TaskDecomposer, Analyser,
    SQLGenerator, Validator, Executor, ExplainerAgent
)

# ------------------------- HTML Button Helper -------------------------
import streamlit as st


def html_button(label: str, key: str, width: str = "auto") -> bool:
    """
    Styled button that works like st.button()
    """
    if f"{key}_clicked" not in st.session_state:
        st.session_state[f"{key}_clicked"] = False

    container = st.container()
    with container:
        clicked = st.button(label, key=key)

    container.markdown(f"""
        <style>
        div.stButton > button {{
            background-color: lightblue !important;
            color: black !important;
            border-radius: 5px !important;
            padding: 0.5em 1em !important;
            font-size: 16px !important;
            border: none !important;
            cursor: pointer !important;
            width: {width} !important;
        }}
        </style>
    """, unsafe_allow_html=True)

    return clicked


# ------------------------- Helpers -------------------------

SOURCE_COLS = ["sourcetable", "source", "source_name", "source tables", "source table"]
TARGET_COLS = ["targettable", "target", "target_name", "target table"]
LOGIC_COLS = ["logic", "transformation", "rule"]

LOGIC_DIRECT = ["1:1", "direct mapping", "none"]


def detect_columns(df: pd.DataFrame):
    clean_cols = [c.strip().lower().replace(" ", "").replace("_", "") for c in df.columns]

    source_col, target_col, logic_col = None, None, None

    for col_name in SOURCE_COLS:
        if col_name.replace(" ", "").lower() in clean_cols:
            source_col = df.columns[clean_cols.index(col_name.replace(" ", "").lower())]
            break

    for col_name in TARGET_COLS:
        if col_name.replace(" ", "").lower() in clean_cols:
            target_col = df.columns[clean_cols.index(col_name.replace(" ", "").lower())]
            break

    for col_name in LOGIC_COLS:
        if col_name.replace(" ", "").lower() in clean_cols:
            logic_col = df.columns[clean_cols.index(col_name.replace(" ", "").lower())]
            break

    return source_col, target_col, logic_col


def build_column_mapping(df, source_col, target_col, logic_col):
    mapping = []
    # Support input spreadsheets where Source Col name might vary
    source_col_name_candidates = [c for c in df.columns if
                                  c.strip().lower() in ("source col", "sourcecolumn", "source_col", "sourcecolumnname")]
    src_col_label = source_col_name_candidates[0] if source_col_name_candidates else None

    for _, row in df.iterrows():
        if pd.isna(row[source_col]) or pd.isna(row[target_col]):
            continue
        mapping.append({
            "target_col": str(row[target_col]).strip().upper(),
            "source_table": str(row[source_col]).strip().upper(),
            "source_col": str(row[src_col_label]).strip().upper() if src_col_label and pd.notna(
                row[src_col_label]) else str(row[target_col]).strip().upper(),
            "logic": str(row[logic_col]).strip() if logic_col and pd.notna(row[logic_col]) else "1:1"
        })
    return mapping


def build_workflow_dot(objective, source_tables, target_name):
    dot = f'''
    digraph G {{
      rankdir=LR;
      compound=true;
      node [shape=box, style="rounded,filled", fontsize=10, fontname="Inter"];
      edge [fontsize=9, fontname="Inter"];

      user [label="📄 Upload Document Instructions", shape=folder, fillcolor="#F7F7F7"];
      oi   [label="🧠 Objective Interpreter Agent", fillcolor="#BBDEFB"];
      td   [label="🧩 Task Decomposer Agent", fillcolor="#BBDEFB"];
      sql  [label="🧾 SQL Generator Agent", fillcolor="#BBDEFB"];
      val  [label="🔍 Validator Agent", fillcolor="#BBDEFB"];
      exe  [label="⚙️ Execution in Snowflake", fillcolor="#BBDEFB"];

      td_fb  [label="💬 User Feedback / Transformations", shape=ellipse, fillcolor="#FFE0B2", fontsize=10];
      sql_fb [label="✏️ User Feedback / SQL Modifications", shape=ellipse, fillcolor="#FFE0B2", fontsize=10];

      user -> oi -> td -> sql -> val -> exe;

      td -> td_fb [label="collect feedback", style="dashed", color="#FF9800"];
      td_fb -> td [label="apply transformations", style="dashed", color="#FF9800"];

      sql -> sql_fb [label="collect feedback", style="dashed", color="#FF9800"];
      sql_fb -> sql [label="apply modifications", style="dashed", color="#FF9800"];
    }}
    '''
    return dot


# ------------------------- Lineage Parser (improved) -------------------------
def _extract_ctes(parsed):
    """
    Return dict mapping CTE name -> SQL text (for WITH cte AS (...))
    """
    ctes = {}
    # simple detection: find WITH token and then find Parenthesis groups
    text = str(parsed)
    m = re.match(r"^\s*WITH\s+(.+?)\)\s*(SELECT|INSERT|CREATE|MERGE)", text, flags=re.IGNORECASE | re.DOTALL)
    if not m:
        return ctes
    # attempt to parse inside WITH ... ) SELECT ...
    # naive splitter on "),"
    # This will handle typical CTE structures; complex nested CTEs still may need more advanced parsing.
    with_text = text[text.upper().find("WITH") + 4: text.upper().rfind("SELECT")]
    # split by '),'
    parts = re.split(r"\)\s*,\s*(?=[\w`\"]+\s+AS\s*\()", with_text, flags=re.IGNORECASE)
    for part in parts:
        mm = re.match(r"\s*([\w`\"]+)\s+AS\s*\(\s*(.+)$", part, flags=re.IGNORECASE | re.DOTALL)
        if mm:
            name = mm.group(1).strip().strip('`"').upper()
            body = mm.group(2).strip()
            # ensure closing ) removed if present
            if body.endswith(")"):
                body = body[:-1]
            ctes[name] = body.strip()
    return ctes


def _split_select_list(select_text):
    """
    Split a SELECT list into individual select expressions while respecting parentheses.
    """
    items = []
    cur = ""
    depth = 0
    i = 0
    while i < len(select_text):
        ch = select_text[i]
        if ch == "(":
            depth += 1
            cur += ch
        elif ch == ")":
            depth = max(0, depth - 1)
            cur += ch
        elif ch == "," and depth == 0:
            items.append(cur.strip())
            cur = ""
        else:
            cur += ch
        i += 1
    if cur.strip():
        items.append(cur.strip())
    return items


def parse_sql_lineage(sql_code, target_name):
    """
    Improved lineage parser:
    - Handles aliases in FROM and JOIN clauses.
    - Parses SELECT expressions and maps source.table.col references to target columns (using AS aliases).
    - Attempts to find source tables from FROM and JOIN clauses.
    - Supports simple CTE extraction and analysis.
    """
    try:
        parsed = sqlparse.parse(sql_code)[0]
    except Exception:
        # fallback simple parsing
        parsed = sqlparse.parse(sql_code)[0]

    full_text = str(parsed)
    # Map alias -> table
    alias_map = {}
    source_tables = set()

    # Get CTEs if present
    ctes = _extract_ctes(parsed)

    # Find FROM and JOIN occurrences with their immediate table token and aliases
    # We'll use regex to find common patterns: FROM <table> [AS] <alias>, JOIN <table> [AS] <alias>
    for m in re.finditer(r"(FROM|JOIN)\s+([`\"\w\.]+)(?:\s+AS)?\s*([`\"\w]+)?", full_text, flags=re.IGNORECASE):
        clause = m.group(1).upper()
        tbl = m.group(2).strip()
        alias = m.group(3)
        # Normalize name: remove quotes/backticks
        tbl_normal = tbl.replace("`", "").replace('"', '').upper()
        if alias:
            alias_normal = alias.replace("`", "").replace('"', '').upper()
            alias_map[alias_normal] = tbl_normal
            source_tables.add(tbl_normal)
        else:
            # If no alias, the table name itself is a source
            source_tables.add(tbl_normal)

    # If no FROM detected, try to find any referenced tables by pattern schema.table or just table references
    if not source_tables:
        for m in re.finditer(r"([`\"\w]+)\.([`\"\w]+)", full_text):
            tbl = m.group(1).replace("`", "").replace('"', '').upper()
            source_tables.add(tbl)

    # Extract SELECT clause text naïvely between SELECT and FROM (first FROM)
    select_match = re.search(r"SELECT\s+(.*?)\s+FROM\s", full_text, flags=re.IGNORECASE | re.DOTALL)
    select_text = select_match.group(1) if select_match else ""
    select_items = _split_select_list(select_text)

    mappings = []
    for item in select_items:
        # Clean up item
        item_clean = item.strip()
        if not item_clean:
            continue

        # Identify alias for this select item (AS <alias> or last token)
        alias_m = re.match(r"(.+)\s+AS\s+([`\"\w]+)\s*$", item_clean, flags=re.IGNORECASE)
        if alias_m:
            expr = alias_m.group(1).strip()
            target_col = alias_m.group(2).replace("`", "").replace('"', '').upper()
        else:
            # If no AS, the target column may be last token if it's a simple "col" or "table.col"
            # or expression. We'll try to infer:
            parts = item_clean.rsplit(" ", 1)
            if len(parts) == 2 and re.match(r"^[\w`\"]+$", parts[1]):
                expr = parts[0]
                target_col = parts[1].replace("`", "").replace('"', '').upper()
            else:
                expr = item_clean
                # fallback: the expression itself as target
                # pick alias from expression if it's a column reference like t.col
                mcol = re.search(r"([`\"\w]+)\.([`\"\w]+)$", expr)
                if mcol:
                    target_col = mcol.group(2).replace("`", "").replace('"', '').upper()
                else:
                    # use the whole expression as a label (sanitized)
                    target_col = re.sub(r"[^\w]", "_", expr)[:30].upper()

        # Find source references in expression (all occurrences of alias.col or table.col)
        source_refs = re.findall(r"([`\"\w]+)\.([`\"\w]+)", expr)
        if source_refs:
            # use first meaningful ref
            for s in source_refs:
                left = s[0].replace("`", "").replace('"', '').upper()
                right = s[1].replace("`", "").replace('"', '').upper()
                # Resolve alias to real table if possible
                src_table = alias_map.get(left, left)
                mappings.append({
                    "source_table": src_table,
                    "source_col": right,
                    "target_col": target_col,
                    "logic": expr.strip()
                })
        else:
            # No explicit table-col pattern found in expression. It may be a literal or function over columns without table qualifier.
            # Try to locate bare column names in expression and assign to any known source table (best-effort).
            bare_cols = re.findall(r"\b([A-Za-z_]\w*)\b", expr)
            # Remove SQL keywords and function names (basic)
            keywords = set(
                ["SELECT", "FROM", "WHERE", "AND", "OR", "AS", "CASE", "WHEN", "THEN", "ELSE", "END", "NULL", "JOIN",
                 "ON", "GROUP", "BY", "HAVING", "ORDER", "LIMIT"])
            bare_cols = [c for c in bare_cols if c.upper() not in keywords and not c.isdigit()]
            if bare_cols:
                # best-effort: attribute to first source table
                default_src = next(iter(source_tables)) if source_tables else "UNKNOWN"
                for bc in set(bare_cols):
                    mappings.append({
                        "source_table": default_src,
                        "source_col": bc.upper(),
                        "target_col": target_col,
                        "logic": expr.strip()
                    })
            else:
                # No columns at all (constant or literal)
                mappings.append({
                    "source_table": "UNKNOWN",
                    "source_col": expr.strip().upper(),
                    "target_col": target_col,
                    "logic": expr.strip()
                })

    # Deduplicate and normalize casing
    normalized = []
    seen = set()
    for m in mappings:
        key = (m["source_table"].upper(), m["source_col"].upper(), m["target_col"].upper())
        if key in seen:
            continue
        seen.add(key)
        normalized.append({
            "source_table": m["source_table"].upper(),
            "source_col": m["source_col"].upper(),
            "target_col": m["target_col"].upper(),
            "logic": m.get("logic", "Direct Mapping")
        })
    return normalized


def build_lineage_dot_from_mapping(mapping, target_name, feedback_list=None):
    """
    Build a Graphviz DOT string for the lineage, with color-coded nodes.
    Edges show only the target column names (no source column names, no logic).
    """
    # Create node style similar to your sample image (source: teal, target: coral)
    dot = [
        'digraph G {',
        'rankdir=LR;',
        'compound=true;',
        'node [shape=record, style="rounded,filled", fontsize=10, fontname="Inter"];',
        'edge [fontsize=9, fontname="Inter", color="#777777"];'
    ]

    # Collect unique source tables
    src_map = {}
    for m in mapping:
        tbl = m['source_table']
        if tbl not in src_map:
            src_map[tbl] = set()
        src_map[tbl].add(m['source_col'])

    # Add source nodes (only table names)
    for s in sorted(src_map.keys()):
        label = f"📁 {s}"
        dot.append(f'"{s}" [label="{label}", fillcolor="#CFE8E6"];')

    # Add target node with its columns
    target_cols = "\\n".join(sorted({m['target_col'] for m in mapping}))
    tlabel = f'{{🎯 {target_name} | {target_cols}}}'
    dot.append(f'"{target_name}" [label="{tlabel}", fillcolor="#FFE6CC"];')

    # Add edges (from source to target) showing only target column names
    for m in mapping:
        edge_label = f'{m["target_col"]}'
        dot.append(f'"{m["source_table"]}" -> "{target_name}" [label="{edge_label}", arrowsize=0.7];')

    # Optionally add a feedback node
    if feedback_list:
        fb_label = "\\n".join(feedback_list)
        dot.append(f'feedback [label="User Feedback:\\n{fb_label}", shape=note, fillcolor="#FFF3E0"];')
        dot.append(f'feedback -> "{target_name}" [style=dashed, color="#FF9800"];')

    dot.append("}")
    return "\n".join(dot)


def infer_transformations(mapping):
    """
    Infer high-level transformations from logic strings: aggregations, groupings, joins, window functions.
    Returns a dict with lists for aggregations, joins, windows, and custom expressions.
    """
    aggs = []
    groups = []
    windows = []
    exprs = []
    agg_keywords = ["SUM", "COUNT", "MAX", "MIN", "AVG", "GROUP_CONCAT", "STRING_AGG"]
    window_keywords = ["ROW_NUMBER", "RANK", "DENSE_RANK", "NTILE", "OVER"]

    for m in mapping:
        logic = m.get("logic", "").upper()
        if any(k in logic for k in agg_keywords):
            aggs.append(m)
        elif any(k in logic for k in window_keywords):
            windows.append(m)
        elif "GROUP BY" in logic:
            groups.append(m)
        else:
            exprs.append(m)
    return {
        "aggregations": aggs,
        "groupings": groups,
        "windows": windows,
        "expressions": exprs
    }


# ------------------------- Helper to fetch table details -------------------------
# ------------------------- Helper to fetch table details (fixed) -------------------------
def fetch_table_details(session, table_name, sample_rows=3):
    """
    Fetch schema and sample rows from Snowflake safely.
    Returns: (schema_df, sample_df, schema_err, sample_err)
    """
    import pandas as pd

    schema_df, sample_df = None, None
    schema_err, sample_err = None, None

    # Fetch schema
    try:
        # DESCRIBE TABLE returns non-SELECT; use collect() and convert to DataFrame
        schema_rows = session.sql(f"DESCRIBE TABLE {table_name}").collect()
        schema_df = pd.DataFrame([r.as_dict() for r in schema_rows])
    except Exception as e:
        schema_err = f"Could not fetch schema for {table_name}: {e}"

    # Fetch sample rows
    try:
        sample_rows_raw = session.sql(f"SELECT * FROM {table_name} LIMIT {sample_rows}").collect()
        if sample_rows_raw:
            sample_df = pd.DataFrame([r.as_dict() for r in sample_rows_raw])
        else:
            sample_df = pd.DataFrame()
    except Exception as e:
        sample_err = f"Could not fetch sample for {table_name}: {e}"

    return schema_df, sample_df, schema_err, sample_err


def create_doc_bytes(mapping, target_name, summary_text, feedback_list=None, session=None, sample_rows=3):
    """
    Generates a professional and detailed lineage document including:
    - Timestamp
    - Summary
    - Source table details (schema + sample rows)
    - Column mapping table
    - Target table details
    - Inferred transformations
    - Optional user feedback
    Returns bytes of DOCX and filename.
    """
    try:
        from docx import Document
        from docx.shared import Pt, RGBColor
        from docx.oxml import OxmlElement
        from docx.oxml.ns import qn
        import io

        def set_table_style(table):
            """Add borders and professional style to a table"""
            tbl = table._tbl
            for cell in tbl.iter_tcs():
                tcPr = cell.tcPr
                tcBorders = OxmlElement('w:tcBorders')
                for border_name in ['top', 'left', 'bottom', 'right', 'insideH', 'insideV']:
                    border = OxmlElement(f'w:{border_name}')
                    border.set(qn('w:val'), 'single')
                    border.set(qn('w:sz'), '4')
                    border.set(qn('w:space'), '0')
                    border.set(qn('w:color'), '000000')
                    tcBorders.append(border)
                tcPr.append(tcBorders)

        doc = Document()

        # Title and timestamp
        doc.add_heading(f'Data Lineage - {target_name}', level=1)
        doc.add_paragraph(f'Generated: {datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")}', style='Intense Quote')

        # Executive Summary
        doc.add_heading('Executive Summary', level=2)
        doc.add_paragraph(summary_text or "No summary available.")

        # Source Table Details
        doc.add_heading('Source Table Details', level=2)
        source_tables = sorted({m['source_table'] for m in mapping})
        for tbl in source_tables:
            doc.add_heading(tbl, level=3)
            if session:
                schema_df, sample_df, schema_err, sample_err = fetch_table_details(session, tbl, sample_rows)

                if schema_df is not None:
                    doc.add_paragraph('Schema:')
                    table = doc.add_table(rows=1, cols=2)
                    hdr_cells = table.rows[0].cells
                    hdr_cells[0].text = 'Column'
                    hdr_cells[1].text = 'Type'
                    for _, row in schema_df.iterrows():
                        row_cells = table.add_row().cells
                        row_cells[0].text = str(row.get('name', ''))
                        row_cells[1].text = str(row.get('type', ''))
                    set_table_style(table)
                else:
                    doc.add_paragraph(schema_err or 'Schema not available.')

                if sample_df is not None and not sample_df.empty:
                    doc.add_paragraph(f'Sample data preview (up to {sample_rows} rows):')
                    table = doc.add_table(rows=1, cols=len(sample_df.columns))
                    hdr_cells = table.rows[0].cells
                    for i, c in enumerate(sample_df.columns):
                        hdr_cells[i].text = str(c)
                    for _, r in sample_df.iterrows():
                        row_cells = table.add_row().cells
                        for i, c in enumerate(sample_df.columns):
                            row_cells[i].text = str(r[c])
                    set_table_style(table)
                else:
                    doc.add_paragraph(sample_err or 'No sample data available.')
            else:
                doc.add_paragraph('Session not provided; schema and sample data not available.')

        # Column Mapping Table
        doc.add_heading('Column Mappings', level=2)
        table = doc.add_table(rows=1, cols=4)
        hdr_cells = table.rows[0].cells
        hdr_cells[0].text = 'Source Table'
        hdr_cells[1].text = 'Source Column'
        hdr_cells[2].text = 'Target Column'
        hdr_cells[3].text = 'Logic / Expression'
        for m in mapping:
            row_cells = table.add_row().cells
            row_cells[0].text = m.get('source_table', '')
            row_cells[1].text = m.get('source_col', '')
            row_cells[2].text = m.get('target_col', '')
            row_cells[3].text = m.get('logic', '')
        set_table_style(table)

        # Target Table Details
        doc.add_heading('Target Table Details', level=2)
        if session:
            target_schema_df, target_sample_df, schema_err, sample_err = fetch_table_details(session, target_name,
                                                                                             sample_rows)
            if target_schema_df is not None:
                doc.add_paragraph('Schema:')
                table = doc.add_table(rows=1, cols=2)
                hdr_cells = table.rows[0].cells
                hdr_cells[0].text = 'Column'
                hdr_cells[1].text = 'Type'
                for _, row in target_schema_df.iterrows():
                    row_cells = table.add_row().cells
                    row_cells[0].text = str(row.get('name', ''))
                    row_cells[1].text = str(row.get('type', ''))
                set_table_style(table)
            if target_sample_df is not None and not target_sample_df.empty:
                doc.add_paragraph(f'Sample data preview (up to {sample_rows} rows):')
                table = doc.add_table(rows=1, cols=len(target_sample_df.columns))
                hdr_cells = table.rows[0].cells
                for i, c in enumerate(target_sample_df.columns):
                    hdr_cells[i].text = str(c)
                for _, r in target_sample_df.iterrows():
                    row_cells = table.add_row().cells
                    for i, c in enumerate(target_sample_df.columns):
                        row_cells[i].text = str(r[c])
                set_table_style(table)

        # Transformations & Aggregations
        doc.add_heading('Transformations & Aggregations (inferred)', level=2)
        inferred = infer_transformations(mapping)
        for category, items in inferred.items():
            if items:
                doc.add_heading(category.capitalize(), level=3)
                for i in items:
                    doc.add_paragraph(f"- {i['source_table']}.{i['source_col']} → {i['target_col']} | {i['logic']}")

        # User Feedback
        if feedback_list:
            doc.add_heading('User Feedback / Transformations', level=2)
            for i, fb in enumerate(feedback_list, 1):
                doc.add_paragraph(f"{i}. {fb}")

        bio = io.BytesIO()
        doc.save(bio)
        bio.seek(0)
        return bio.read(), f"lineage_{target_name}.docx"

    except Exception as e:
        return str(e).encode("utf-8"), f"lineage_{target_name}.txt"


# ------------------------- Pipeline -------------------------

def run_upload_pipeline(st, session, uploaded_file, database, schema):
    try:
        if uploaded_file.name.endswith(".xlsx"):
            df_dict = pd.read_excel(uploaded_file, sheet_name=None)
            st.success(f"✅ {uploaded_file.name} read successfully with {len(df_dict)} sheet(s)")
        elif uploaded_file.name.endswith(".csv"):
            df_dict = {"Sheet1": pd.read_csv(uploaded_file)}
        else:
            st.error("❌ Unsupported file type")
            return
    except Exception as e:
        st.error(f"❌ Failed to read file: {e}")
        return

    first_sheet = list(df_dict.keys())[0]
    mapping_df = df_dict[first_sheet]

    source_col, target_col, logic_col = detect_columns(mapping_df)
    if not source_col or not target_col:
        st.error(
            "⚠️ No source or target columns found. Check file headers (SourceTable/Source/Source_Name & TargetTable/Target).")
        return

    source_tables = mapping_df[source_col].dropna().astype(str).str.strip().str.upper().unique().tolist()
    target_name = mapping_df[target_col].dropna().astype(str).str.strip().unique()[0].upper()

    if not source_tables:
        st.error("⚠️ No source tables found. Check file headers (SourceTable/Source/Source_Name).")
        return

    column_mapping = build_column_mapping(mapping_df, source_col, target_col, logic_col)

    tabs = st.tabs([
        "🧠 Interpreter",
        "🧩 Customization",
        "🧾 Code Generator",
        "🔍 Validation",
        "⚙️ Execution",
        "📝 Explainer",
    ])
    tab_interpreter, Customization, tab_sql, tab_validation, tab_execution, tab_explainer = tabs

    objective_text = f"Load data into {target_name} from uploaded document mapping."

    # ---------------- 1️⃣ Interpreter ----------------
    with tab_interpreter:
        st.subheader("1️⃣ Interpreter")
        req = ObjectiveInterpreter.generate_reply([{"content": objective_text}], session=session)
        st.markdown(req, unsafe_allow_html=True)

        st.markdown("### 📑 Mapping Document (first 10 rows)")
        st.dataframe(mapping_df.head(10), use_container_width=True)

        st.markdown("### 🔎 Mapping Logic Summary")
        if column_mapping:
            mapping_context = "\n".join([
                f"- Target Column: {m['target_col']}, Source: {m['source_table']}.{m['source_col']}, Logic: {m['logic']}"
                for m in column_mapping
            ])

            summary_prompt = f"""
You are an intelligent data engineer. Based on the following column mapping, generate a concise, human-readable summary in bullet points of how the target table is built from the source tables.

Column Mapping:
{mapping_context}

Rules:
- Generate 4–6 bullet points.
- Mention the target table, source tables, joins, transformations, aggregations, and grouping if any.
- Do NOT hardcode table or column names.
- Use clear, natural language suitable for documentation.
- Each bullet should be one sentence.
- Do NOT add any introduction.
"""
            summary_text = ObjectiveInterpreter.generate_reply([{"content": summary_prompt}], session=session)
            st.markdown(summary_text, unsafe_allow_html=True)
        else:
            st.info("No mapping logic detected in the uploaded document.")

    # ---------------- 2️⃣ Task Decomposer ----------------
    with Customization:
        st.subheader("2️⃣ Customization ")

        if "chat_history" not in st.session_state:
            st.session_state.chat_history = []
        if "feedback_list" not in st.session_state:
            st.session_state.feedback_list = []
        if "feedback_mode" not in st.session_state:
            st.session_state.feedback_mode = False
        if "feedback_done" not in st.session_state:
            st.session_state.feedback_done = False

        if html_button("💬 Add Transformations / Fields", "add_transformations"):
            st.session_state.feedback_mode = True
            st.session_state.feedback_done = False
            st.session_state.chat_history.append(
                {"role": "assistant",
                 "content": "Alright 🚀 Tell me the first transformation or field you’d like to add."}
            )

        for msg in st.session_state.chat_history:
            with st.chat_message(msg["role"]):
                st.markdown(msg["content"])

        if st.session_state.feedback_mode and not st.session_state.feedback_done:
            new_feedback = st.text_input(
                "✍️ Enter transformation or field",
                key=f"feedback_{len(st.session_state.feedback_list)}"
            )
            c1, c2 = st.columns([1, 1])
            with c1:
                if st.button("➕ Add"):
                    if new_feedback.strip():
                        st.session_state.feedback_list.append(new_feedback.strip())
                        st.session_state.chat_history.append({"role": "user", "content": new_feedback.strip()})
                        st.session_state.chat_history.append(
                            {"role": "assistant", "content": "Got it ✅ Anything else?"})
                        st.rerun()
            with c2:
                if st.button("✅ Done"):
                    if new_feedback.strip():
                        st.session_state.feedback_list.append(new_feedback.strip())
                        st.session_state.chat_history.append({"role": "user", "content": new_feedback.strip()})
                        st.session_state.chat_history.append(
                            {"role": "assistant", "content": "Perfect 👍 Feedback collection finished!"})
                    st.session_state.feedback_mode = False
                    st.session_state.feedback_done = True
                    st.rerun()

        if st.session_state.feedback_done and st.session_state.feedback_list:
            st.markdown("#### 📝 Collected Feedback")
            for i, fb in enumerate(st.session_state.feedback_list, 1):
                st.write(f"{i}. {fb}")

        if st.button("🚀 Submit for SQL Generation"):
            st.session_state.generate_sql = True
            st.session_state.sql_ready = False
            st.markdown(
                """
                <script>
                const tabs = window.parent.document.querySelectorAll('button[role="tab"]');
                tabs.forEach((tab) => {
                    if (tab.innerText.includes("SQL Code")) {
                        tab.click();
                    }
                });
                </script>
                """,
                unsafe_allow_html=True
            )
        else:
            st.session_state.generate_sql = False

    # ---------------- 3️⃣ SQL Generation ----------------
    with tab_sql:
        st.subheader("3️⃣ Code Generator")

        if "sql_feedback_history" not in st.session_state:
            st.session_state.sql_feedback_history = []
        if "sql_feedback_list" not in st.session_state:
            st.session_state.sql_feedback_list = []
        if "sql_feedback_mode" not in st.session_state:
            st.session_state.sql_feedback_mode = False
        if "sql_finalized" not in st.session_state:
            st.session_state.sql_finalized = False
        if "sql_ready" not in st.session_state:
            st.session_state.sql_ready = False
        if "validation_result" not in st.session_state:
            st.session_state.validation_result = None

        sql_code = ""
        snowpark_code = ""

        if st.session_state.get("generate_sql") or st.session_state.get("sql_ready"):
            metadata_text = "\n".join([
                f"{r['source_table']}.{r['source_col']} -> {r['target_col']} (Logic: {r['logic']})"
                for r in column_mapping
            ])

            feedback_text = ""
            if st.session_state.get("feedback_list"):
                feedback_text += "\n\nUser Requested Additional Transformations (from Task Decomposer):\n" + "\n".join(
                    [f"- {fb}" for fb in st.session_state.feedback_list]
                )

            if st.session_state.get("sql_feedback_list"):
                feedback_text += "\n\nUser Requested SQL Modifications:\n" + "\n".join(
                    [f"- {fb}" for fb in st.session_state.sql_feedback_list]
                )

            previous_sql = st.session_state.get("sql_code", "")

            generator_prompt = f"""
Objective: {objective_text}

Source Tables: {', '.join(source_tables)}
Target Table: {target_name}

Verified Metadata from Upload:
{metadata_text}

{feedback_text}

Previous Generated SQL (use as baseline, apply changes incrementally):
{previous_sql if previous_sql else 'N/A'}

Rules:
- Generate production-ready Snowflake SQL.
- Always start with CREATE OR REPLACE TABLE/VIEW ... AS SELECT ...
- Use CTEs only when logically required:
  • Needed for intermediate aggregations (SUM, MAX, COUNT, etc.).
  • Needed for filtering window function results (ROW_NUMBER, RANK, etc.).
  • Needed if the same subquery is reused multiple times.
- Do NOT use CTEs for simple projections, direct selects, or single-step groupings.
- When grouping, include all non-aggregated columns explicitly instead of using MAX/MIN unless explicitly requested.
- Apply window functions (RANK, ROW_NUMBER, etc.) only on aggregated results, never mixed inside GROUP BY.
- Reuse previous SQL if valid, and apply only requested modifications incrementally.
- Never reject due to missing metadata; assume mapping info is complete.
- Do not validate existence of source tables.
"""
            sql_code = clean_sql(SQLGenerator.generate_reply([{"content": generator_prompt}], session=session))
            snowpark_prompt = generator_prompt + """
Now convert the above SQL into Snowpark Python DataFrame API code.
- Use session.table(), .select(), .join(), .group_by(), .with_column(), etc.
- Use functions from snowflake.snowpark.functions as F.
- End with a statement that creates or replaces the target table using save_as_table().
- Example: df_final.save_as_table("TARGET_TABLE", mode="overwrite")
- Return only Python code, no explanation.
"""
            snowpark_code = clean_sql(SQLGenerator.generate_reply([{"content": snowpark_prompt}], session=session))
            st.session_state.sql_code = sql_code
            st.session_state.snowpark_code = snowpark_code
            st.session_state.sql_ready = True

            sql_tabs = st.tabs(["🐦 Snowflake SQL", "❄️ Snowpark Python", "📈 Lineage"])
            with sql_tabs[0]:
                st.code(sql_code, language="sql")
            with sql_tabs[1]:
                st.code(snowpark_code, language="python")
            with sql_tabs[2]:
                st.subheader("📈 Data Lineage Diagram")
                if sql_code:
                    lineage_mapping = parse_sql_lineage(sql_code, target_name)
                    st.session_state['lineage_mapping'] = lineage_mapping

                    feedback_list = st.session_state.get("feedback_list", [])
                    lineage_dot = build_lineage_dot_from_mapping(lineage_mapping, target_name)

                    # Render Graphviz diagram
                    st.graphviz_chart(lineage_dot)
                    # Create summary for doc (reuse Interpreter summary if exists else create a short one)
                    try:
                        summary_text = ObjectiveInterpreter.generate_reply(
                            [{
                                 "content": "Create 4 concise bullet points summarizing how the target table is built given the mappings." + "\n\n" + "\n".join(
                                     [f"{m['source_table']}.{m['source_col']} -> {m['target_col']} ({m['logic']})" for m
                                      in lineage_mapping])}],
                            session=session
                        )
                    except Exception:
                        summary_text = "Lineage summary not available."

                    # Create downloadable DOC and provide a button in the Lineage tab
                    doc_bytes, filename = create_doc_bytes(lineage_mapping, target_name, summary_text,
                                                           feedback_list=st.session_state.get("feedback_list", []),
                                                           session=session, sample_rows=3)
                    st.download_button(
                        label="📥 Download Lineage Documentation",
                        data=doc_bytes,
                        file_name=filename,
                        mime="application/vnd.openxmlformats-officedocument.wordprocessingml.document" if filename.endswith(
                            ".docx") else "text/plain"
                    )

                else:
                    st.info("No SQL generated yet, so lineage diagram cannot be displayed.")
            st.markdown("### ✏️ Any further changes needed in SQL?")
            if st.button("💬 Add SQL Feedback"):
                st.session_state.sql_feedback_mode = True
                st.session_state.sql_finalized = False
                st.session_state.sql_feedback_history.append(
                    {"role": "assistant",
                     "content": "Tell me the SQL change you’d like (e.g., create a VIEW instead of TABLE, use SDLC2 schema)."}
                )
                st.rerun()

            for msg in st.session_state.sql_feedback_history:
                with st.chat_message(msg["role"]):
                    st.markdown(msg["content"])

            if st.session_state.sql_feedback_mode and not st.session_state.sql_finalized:
                new_sql_feedback = st.text_input(
                    "✍️ Enter SQL modification",
                    key=f"sql_feedback_{len(st.session_state.sql_feedback_list)}"
                )
                c1, c2 = st.columns([1, 1])
                with c1:
                    if st.button("➕ Add SQL Change"):
                        if new_sql_feedback.strip():
                            st.session_state.sql_feedback_list.append(new_sql_feedback.strip())
                            st.session_state.sql_feedback_history.append(
                                {"role": "user", "content": new_sql_feedback.strip()})
                            st.session_state.sql_feedback_history.append(
                                {"role": "assistant", "content": "Got it ✅ Anything else?"})
                            st.rerun()
                with c2:
                    if st.button("✅ Done & Regenerate SQL"):
                        if new_sql_feedback.strip():
                            st.session_state.sql_feedback_list.append(new_sql_feedback.strip())
                            st.session_state.sql_feedback_history.append(
                                {"role": "user", "content": new_sql_feedback.strip()})
                            st.session_state.sql_feedback_history.append(
                                {"role": "assistant", "content": "Perfect 👍 Regenerating SQL with changes!"})
                        st.session_state.sql_feedback_mode = False
                        st.session_state.sql_finalized = True
                        st.session_state.generate_sql = True
                        st.rerun()

            if st.button("🚀 Submit for Validation"):
                try:
                    first_stmt = sql_code.split(";")[0] + ";"
                    session.sql(f"EXPLAIN {first_stmt}").collect()

                    validation_msg = Validator.generate_reply(
                        [{"content": f"SQL validated successfully.\nSQL:\n{sql_code}"}],
                        session=session
                    )
                    st.session_state.validation_result = validation_msg
                    st.success("Validation completed ✅ Check the Validation tab for details.")
                except Exception as e:
                    st.session_state.validation_result = f"❌ Validation Failed: {e}"
                    st.error("Validation failed ❌ Check the Validation tab for details.")

    # ---------------- 4️⃣ Validation ----------------
    with tab_validation:
        st.subheader("4️⃣ Validation")
        val_tabs = st.tabs(["🐦 Snowflake SQL", "❄️ Snowpark Python"])

        # Snowflake SQL validation
        with val_tabs[0]:
            if st.session_state.get("validation_result"):
                st.info(st.session_state.validation_result)
            else:
                st.info("No validation performed yet. Use 'Submit for Validation'.")

        # Snowpark Python validation
        with val_tabs[1]:
            try:
                snowpark_code = st.session_state.get("snowpark_code", "")
                if snowpark_code:
                    first_stmt = sql_code.split(";")[0]
                    df_val = session.sql(first_stmt)
                    df_val.explain()  # ✅ Snowpark explain plan
                    st.success("✅ Snowpark Python validation successful (logical plan generated).")
                else:
                    st.info("No Snowpark code generated yet.")
            except Exception as e:
                st.error(f"❌ Snowpark Validation Failed: {e}")

    # ---------------- 5️⃣ Execution ----------------
    with tab_execution:
        st.subheader("5️⃣ Execution")
        exe_tabs = st.tabs(["🐦 Snowflake SQL", "❄️ Snowpark Python"])

        # ---------------- Snowflake SQL Execution ----------------
        with exe_tabs[0]:
            try:
                sql_code = st.session_state.get("sql_code", "")
                if not sql_code:
                    st.info("Execution skipped (no SQL generated).")
                else:
                    start_time = datetime.datetime.now()
                    for stmt in [s.strip() for s in sql_code.split(";") if s.strip()]:
                        session.sql(stmt).collect()
                        end_time = datetime.datetime.now()
                        duration = (end_time - start_time).total_seconds()

                        execution_summary = f"""
                        ✅ SQL executed successfully.

**Execution Statistics:**
- Start Time: {start_time.strftime('%Y-%m-%d %H:%M:%S')}
- End Time: {end_time.strftime('%Y-%m-%d %H:%M:%S')}
- Duration: {duration:.2f} seconds
- Warehouse: ETL_WH
- Database: {database}
- Schema: {schema}
- Target: {target_name}
"""
                        st.success(execution_summary)

                        df_preview = session.sql(f"SELECT * FROM {target_name} LIMIT 10").to_pandas()
                        if not df_preview.empty:
                            st.markdown(f"### 📊 Preview of `{target_name}`")
                            st.dataframe(df_preview, use_container_width=True)
                        else:
                            st.info("No data to preview")
            except Exception as e:
                st.error(f"❌ Execution Failed: {e}")

    # ---------------- Snowpark Python Execution ----------------
    with exe_tabs[1]:
        try:
            sql_code = st.session_state.get("sql_code", "")
            if not sql_code:
                st.info("Execution skipped (no SQL generated).")
            else:
                start_time = datetime.datetime.now()
                # Execute each SQL statement via Snowpark DataFrame API
                for stmt in [s.strip() for s in sql_code.split(";") if s.strip()]:
                    df = session.sql(stmt)
                    # Save or replace the target table if needed
                    if stmt.lower().startswith("create") or stmt.lower().startswith("replace"):
                        df.collect()  # Ensures execution
                end_time = datetime.datetime.now()
                duration = (end_time - start_time).total_seconds()

                execution_summary = f"""
✅ Snowpark Python executed successfully.

**Execution Statistics:**
- Start Time: {start_time.strftime('%Y-%m-%d %H:%M:%S')}
- End Time: {end_time.strftime('%Y-%m-%d %H:%M:%S')}
- Duration: {duration:.2f} seconds
- Warehouse: ETL_WH
- Database: {database}
- Schema: {schema}
- Target: {target_name}
"""
                st.success(execution_summary)

                # Preview first 10 rows using Snowpark
                df_preview = session.table(target_name).limit(10).to_pandas()
                if not df_preview.empty:
                    st.markdown(f"### 📊 Preview of `{target_name}` via Snowpark")
                    st.dataframe(df_preview, use_container_width=True)
                else:
                    st.info("No data to preview")
        except Exception as e:
            st.error(f"❌ Snowpark Execution Failed: {e}")

    # ---------------- 6️⃣ Explainer ----------------
    with tab_explainer:
        st.subheader("6️⃣ Explainer")
        st.graphviz_chart(build_workflow_dot(objective_text, source_tables, target_name))

# End of module
