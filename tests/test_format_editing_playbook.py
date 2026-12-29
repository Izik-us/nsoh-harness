from nsoh.core.prompting import CONTRACT, FORMAT_PLAYBOOK


def test_system_prompt_contains_explicit_notebook_editing_contract():
    required = (
        "CELL_SELECTOR_JSON", "CELL_READ_RECEIPT", "read_receipt", "edit_notebook_cell",
        "Never infer 'last cell'",
    )
    for phrase in required:
        assert phrase in CONTRACT


def test_format_playbook_contains_notebook_structure_and_format_rules():
    required = (
        "execution_count=null", "outputs=[]", "nbformat_minor",
        "metadata object", "Never guess a cell",
        "JavaScript/TypeScript", "JSON", "YAML", "TOML", "HTML",
        "CSS/SCSS", "SQL", "MATLAB", "CSV",
        "validate the proposed result", "Never claim a format is supported",
    )
    for phrase in required:
        assert phrase in FORMAT_PLAYBOOK
