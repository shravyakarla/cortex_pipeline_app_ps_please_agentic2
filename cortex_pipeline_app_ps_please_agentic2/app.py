import streamlit as st
from core.ui import run_ui  # ✅ notice core.ui instead of just ui


def main():
    st.set_page_config(
        page_title="Cortex Agent Pipeline",
        layout="wide",
        initial_sidebar_state="expanded"
    )
    run_ui()


if __name__ == "__main__":
    main()