import streamlit as st
import time


# ---------- USER PAGE ----------
def render_user_page():
    st.header("👤 User Mode")

    # Objective input
    st.text_area("Enter your Objective", placeholder="Type your data transformation objective here...")

    # Run button
    if st.button("Run Pipeline"):
        # Step 1: show "Agent thinking..."
        with st.spinner("🤔 Agent is thinking..."):
            time.sleep(3)  # simulate AI processing

        st.success("✅ Pipeline executed successfully!")

        # Step 2: show subtabs vertically
        st.subheader("📌 Agent Steps")
        tab = st.radio(
            "Choose step to explore:",
            ["SQL Code", "Design Doc", "Validation Result", "Test Case Doc", "Execution Log"],
            index=0
        )

        # Step 3: simulate agent working in each tab
        if tab == "SQL Code":
            st.info("🧠 Agent is generating SQL Code...")
            time.sleep(2)
            st.code("SELECT * FROM CUSTOMERS;", language="sql")

        elif tab == "Design Doc":
            st.info("📄 Agent is preparing Design Document...")
            time.sleep(2)
            st.write("Here’s the design doc...")

        elif tab == "Validation Result":
            st.info("✅ Agent is validating results...")
            time.sleep(2)
            st.write("Validation passed successfully.")

        elif tab == "Test Case Doc":
            st.info("🧪 Agent is preparing test cases...")
            time.sleep(2)
            st.write("Generated test cases here.")

        elif tab == "Execution Log":
            st.info("📜 Agent is logging execution details...")
            time.sleep(2)
            st.write("Execution log goes here.")


# ---------- DEVELOPER PAGE ----------
def render_developer_page():
    st.header("👨‍💻 Developer Mode")

    st.text_area("SQL/Code Input", placeholder="Write or paste SQL/Code here...")

    if st.button("Run Developer Pipeline"):
        with st.spinner("🔍 Developer agent is analyzing..."):
            time.sleep(3)
        st.success("✅ Developer pipeline executed.")


# ---------- MAIN UI RUNNER ----------
def run_ui():
    st.sidebar.title("🔀 Choose Mode")
    mode = st.sidebar.radio("Select:", ["User", "Developer"])

    if mode == "User":
        render_user_page()
    else:
        render_developer_page()
