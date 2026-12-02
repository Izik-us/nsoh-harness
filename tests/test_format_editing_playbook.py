from nsoh.prompting import FORMAT_PLAYBOOK


def test_system_prompt_contains_explicit_notebook_editing_contract():
    required = (
        "CELL_SELECTOR_JSON", "expected_source", "edit_notebook_cell",
        "execution_count=null", "outputs=[]", "nbformat_minor",
        "cell_type", "metadata object", "Never guess a cell",
    )
    for phrase in required:
        assert phrase in FORMAT_PLAYBOOK


def test_system_prompt_contains_format_specific_write_and_validation_rules():
    required = (
        "JavaScript/TypeScript", "JSON", "YAML", "TOML", "HTML",
        "CSS/SCSS", "SQL", "MATLAB", "CSV",
        "validate the proposed result", "Never claim a format is supported",
    )
    for phrase in required:
        assert phrase in FORMAT_PLAYBOOK
