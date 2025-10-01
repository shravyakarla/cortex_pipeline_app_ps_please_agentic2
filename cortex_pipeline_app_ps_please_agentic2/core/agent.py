try:
    from autogen import ConversableAgent
except Exception:
    ConversableAgent = object  # Fallback

from core.cortex_client import cortex_complete


class CortexAutoGenAgent(ConversableAgent):
    """ConversableAgent routed to Snowflake Cortex."""

    def __init__(self, name: str, role: str, style: str = "formal"):
        try:
            super().__init__(name=name, system_message=role, llm_config=None)
        except Exception:
            pass
        self._agent_name = name
        self.role = role
        self.style = style

    @property
    def agent_name(self) -> str:
        return self._agent_name

    def generate_reply(self, messages, sender=None, **kwargs):
        last = messages[-1]["content"] if messages else ""
        prompt = f"""
You are {self._agent_name}.
Role: {self.role}.
Respond in a {self.style}, human-readable, factual, and non-hallucinated way.

⚠️ RULES:
- If a table or column is missing, explicitly state: "❌ Table <name> not found" or "❌ Column <name> not found".
- Do not hallucinate or assume metadata.
- Only use verified Snowflake metadata provided in the context.

User request / objective:
{last}
"""
        session = kwargs.get("session")
        return cortex_complete(session, prompt)


# ---------------- Agent Instances ----------------
ObjectiveInterpreter = CortexAutoGenAgent(
    "Objective Interpreter",
    role="Restates the high-level goal in plain language and context.",
    style="clear and conversational",
)

TaskDecomposer = CortexAutoGenAgent(
    "Task Decomposer",
    role=("Breaks down the objective into modular subtasks.\n"
          "- Perform goal decomposition\n"
          "- Identify dependencies among subtasks\n"
          "- Output a clear ordered task list."),
    style="step-by-step and practical",
)

Analyser = CortexAutoGenAgent(
    "Analyser",
    role=("Analyses the user objective strictly based on Snowflake metadata.\n"
          "- Identify existing source tables and columns\n"
          "- Report ❌ errors for missing tables/columns\n"
          "- Explain joins, filters, transformations only with verified metadata\n"
          "- Show how data will be loaded into the target table"),
    style="critical and analytical",
)

SQLGenerator = CortexAutoGenAgent(
    "SQL Generator",
    role=("Generates valid and optimized Snowflake SQL code only.\n"
          "- If metadata errors exist, return ❌ error messages instead of SQL."),
    style="technical and precise",
)

Validator = CortexAutoGenAgent(
    "Validator",
    role="Validates SQL correctness and highlights errors if any.",
    style="constructive and detailed",
)

Simulator = CortexAutoGenAgent(
    "Simulator",
    role="Simulates SQL execution (using EXPLAIN) and explains query plan.",
    style="realistic and factual",
)

TestCaseAgent = CortexAutoGenAgent(
    "Test Case Agent",
    role="Generates test cases and SELECT-only SQL queries to validate correctness.",
    style="precise and QA-focused",
)

Executor = CortexAutoGenAgent(
    "Executor",
    role="Executes SQL safely in Snowflake.",
    style="factual and concise",
)

# ---------------- New Agents ----------------
ExplainerAgent = CortexAutoGenAgent(
    "Explainer Agent",
    role=("Produces human-readable rationale, traceability, reasoning, and markdown output.\n"
          "- Only use SQL, metadata, and objective as sources\n"
          "- Do NOT hallucinate data or tables"),
    style="clear, analytical, and explanatory",
)

HumanApprovalAgent = CortexAutoGenAgent(
    "Human Approval Agent",
    role=("Interfaces with humans for strategic decisions and approvals.\n"
          "- Capture feedback and decisions in UI prompts\n"
          "- Guide next steps if manual intervention is needed"),
    style="interactive and human-focused",
)

def get_clarifying_questions(objective: str, metadata: dict) -> list[str]:
    qs = []
    if "join" in objective.lower():
        qs.append("Which columns form the join keys for the tables mentioned?")
    if "aggregate" in objective.lower() or "sum" in objective.lower():
        qs.append("Which numeric column(s) should be aggregated?")
    # add more keyword checks as you like
    return qs

