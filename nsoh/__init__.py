"""NSOH: Dynamic Neuro-Symbolic Orchestration Harness.

The model never sees the repository. Symbolic tools (AST index, call graph,
retrieval, verifiers) compile a small verified context per atomic task; the
model only fills typed slots (targets, edits); a state machine owns control flow.
"""
__version__ = "0.4.1"
