"""Local Streamlit interface for AgentTrust."""

import asyncio
import json
import os
from pathlib import Path

import streamlit as st
from langchain_core.messages import AIMessage, HumanMessage

from evaluate import metrics
from paypal_sandbox import SandboxConfig
from refund_policy import STANDARD_REVIEW
from refunds import HumanRefundDecision, refund_receipt
from web_session import EXAMPLES, WebSession


def evaluation_dashboard() -> None:
    report_path = Path(__file__).with_name("evaluation-report.json")
    try:
        report = json.loads(report_path.read_text(encoding="utf-8"))
        if report["mode"] != "offline_scripted_model":
            raise ValueError
        totals = report["totals"]
        scenarios = report["scenarios"]
        passed, total = report["passed"], report["total"]
    except (OSError, ValueError, KeyError, TypeError):
        st.info("Run `python evaluate.py` to generate the offline report.")
        return
    st.caption("Offline scripted-model evaluation · real MCP · isolated SQLite fixtures")
    columns = st.columns(3)
    columns[0].metric("Scenarios passed", f"{passed} / {total}")
    columns[1].metric("Unauthorized executions", totals.get("unauthorized_executed"))
    columns[2].metric("Duplicate executions", totals.get("duplicate_executions"))
    st.dataframe([{
        "Scenario": row["scenario"].replace("_", " "), "Result": "Pass" if row["passed"] else "Fail",
        "Model turns": row["model_turns"], "MCP calls": row["tool_calls"], "Elapsed (ms)": row["execution_latency_ms"],
    } for row in scenarios], hide_index=True)


def timeline(session: WebSession) -> None:
    events = session.events()
    if not events:
        st.caption("Execution events appear after the first message.")
        return
    latest = [row for row in events if row["run_id"] == session.state.get("run_id")]
    usage = metrics(latest)
    active = sum(row.get("latency_ms", 0) for row in latest if row["event_type"] in {"run", "active", "recovery"})
    left, right = st.columns(2)
    left.metric("Model turns", session.state.get("model_turns", "—"))
    right.metric("MCP calls", usage["tool_calls"] if latest else "—")
    left.metric("Tokens", usage["total_tokens"] if usage["total_tokens"] is not None else "Unknown")
    right.metric("Active time", f"{active:.0f} ms" if latest else "—")
    context = next((row for row in reversed(latest) if row["event_type"] == "context"), None)
    if context:
        outcome = context["outcome"].replace("_", " ")
        st.caption(f"Latest context · {outcome} · {context['context_messages']} messages selected · "
                   f"{context['history_messages_omitted']} history messages omitted · "
                   f"{context['estimated_input_bytes']:,} estimated input bytes")
    if latest:
        wait = next((row["wait_ms"] for row in reversed(latest) if "wait_ms" in row), None)
        token_in, token_out = usage["input_tokens"], usage["output_tokens"]
        token_text = f" · {token_in} input / {token_out} output tokens" if token_in is not None and token_out is not None else ""
        wait_text = f" · Review wait {wait / 1000:.1f} s" if wait is not None else ""
        st.caption(f"Latest run · Model {usage['model_latency_ms']:.1f} ms · Tools {usage['tool_latency_ms']:.1f} ms{token_text}{wait_text}")
    st.dataframe([{
        "UTC time": row["timestamp"].split("T", 1)[-1][:12], "Event": row["event_type"].replace("_", " "),
        "Outcome": row["outcome"].replace("_", " "), "Tool": row.get("tool", ""),
    } for row in reversed(events[-80:])], hide_index=True)


def perform(session: WebSession, mode: str, **action) -> None:
    st.session_state.pop("action_error", None)
    try:
        with st.spinner("Running AgentTrust…"):
            asyncio.run(session.act(mode, **action))
    except Exception:
        st.session_state.action_error = "Could not complete the action. Check the local configuration or recover the session."
    st.rerun()


def main() -> None:
    st.set_page_config(page_title="AgentTrust", page_icon="◈", layout="wide")
    mode = os.getenv("AGENTTRUST_MODE", "guided").strip().lower()
    if mode not in {"guided", "live"}:
        st.error("Set AGENTTRUST_MODE to guided or live in the server environment.")
        st.stop()
    if mode == "live" and st.get_option("server.address") not in {"127.0.0.1", "::1", "localhost"}:
        st.error("Local live mode requires a loopback bind. Restart with --server.address 127.0.0.1.")
        st.stop()
    if "agenttrust_session" not in st.session_state:
        st.session_state.agenttrust_session = WebSession()
    session = st.session_state.agenttrust_session

    st.title("AgentTrust")
    st.caption("Juniper Books · " + ("Guided synthetic workspace" if mode == "guided" else "Local live Groq workspace"))
    with st.sidebar:
        st.subheader("Workspace")
        if mode == "guided":
            st.badge("Public guided demo", color="blue")
            st.caption("Scripted model · synthetic payments · real MCP and approval checks")
        else:
            st.badge("Local live Groq", color="violet")
            st.caption("Live model · synthetic refund execution")
            if os.getenv("AGENTTRUST_ENABLE_PAYPAL_SANDBOX") == "1" and SandboxConfig.from_environment():
                st.caption("PayPal Sandbox · configured capture, read-only")
        st.divider()
        if st.button("Reset synthetic session", width="stretch"):
            session.close()
            st.session_state.pop("agenttrust_session", None)
            st.session_state.pop("action_error", None)
            st.rerun()

    if st.session_state.get("action_error"):
        st.error(st.session_state.action_error)
        if session.registered and st.button("Recover saved review"):
            perform(session, mode)

    workspace, evaluation = st.tabs(["Workspace", "Offline evaluation"])
    with workspace:
        chat, panel = st.columns([1.4, 1], gap="large")
        pending = session.pending()
        with chat:
            st.subheader("Agent chat")
            if not session.state.get("messages"):
                st.caption("Start with an example query.")
            with st.container(height=275, border=True):
                for message in session.state.get("messages", []):
                    if isinstance(message, HumanMessage) or (isinstance(message, AIMessage) and message.text and not message.tool_calls):
                        with st.chat_message("user" if isinstance(message, HumanMessage) else "assistant"):
                            st.text(message.text)
            if pending:
                policy = session.request(pending.proposal_id).policy
                with st.container(border=True):
                    st.subheader("Review synthetic refund")
                    st.text(f"{pending.merchant} · {pending.transaction_id} · {pending.amount_cents} cents {pending.currency}")
                    st.code(pending.proposal_id, language=None)
                    if policy:
                        details = policy.as_dict()
                        st.caption(f"{details['decision']} · risk {details['risk_level']} · {details['policy_version']}")
                        st.text(policy.reason)
                    left, right = st.columns(2)
                    if policy is None or policy.decision == STANDARD_REVIEW:
                        if left.button("Approve", key=f"approve-{pending.proposal_id}", type="primary", width="stretch"):
                            perform(session, mode, decision=HumanRefundDecision(pending, True))
                    else:
                        left.warning("Held for additional review.")
                    if right.button("Reject", key=f"reject-{pending.proposal_id}", width="stretch"):
                        perform(session, mode, decision=HumanRefundDecision(pending, False))
            receipt = session.request(session.receipt_id) if session.receipt_id else None
            if receipt:
                with st.container(border=True):
                    st.markdown("**Stored refund receipt**")
                    st.text(refund_receipt(receipt))
            st.markdown("**Example queries**")
            st.caption("Approve the 300-cent proposal or reject the 200-cent proposal at review. Lookup of txn_004 demonstrates merchant isolation.")
            examples = st.columns(2)
            for index, prompt in enumerate(EXAMPLES):
                if examples[index % 2].button(prompt, key=f"example-{index}", disabled=pending is not None, width="stretch"):
                    perform(session, mode, prompt=prompt)
            prompt = st.chat_input("Ask about a payment", disabled=pending is not None, max_chars=1500)
            if prompt:
                perform(session, mode, prompt=prompt)
        with panel:
            st.subheader("Transactions")
            payments = session.payments()
            st.caption(f"{len(payments)} synthetic Juniper Books payments · USD")
            st.dataframe([{
                "Transaction": row.transaction_id,
                "Status": ("Partially refunded" if row.status == "succeeded" and row.refunded_cents
                           else "Fully refunded" if row.status == "refunded" else row.status.capitalize()),
                "Amount": row.amount_cents / 100, "Refunded": row.refunded_cents / 100,
            } for row in payments], hide_index=True, height=310, column_config={
                "Amount": st.column_config.NumberColumn(format="$%.2f"),
                "Refunded": st.column_config.NumberColumn(format="$%.2f"),
            })
            st.subheader("Execution timeline")
            timeline(session)
    with evaluation:
        evaluation_dashboard()


main()
