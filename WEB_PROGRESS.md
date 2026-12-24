# WEB PROGRESS

Resume file. Requirements and the ordered step list: WEB_TRACE.md. Working rules: WEB_EXEC_PROTOCOL.md.

## Decisions
- Search providers: SearXNG (if web_searx_url is set), Brave API (if NSOH_BRAVE_API_KEY is set), DuckDuckGo HTML; plus the specialised sources of spec 3.3. No Google, no Bing.

## Baseline
- 774 passed, 10 skipped, 0 failed
- no failures

## File plan
- nsoh/web/__init__.py
- nsoh/web/policy.py
- nsoh/web/net.py
- nsoh/web/extract.py
- nsoh/web/cache.py
- nsoh/web/browse.py
- nsoh/web/search.py
- nsoh/web/tools.py
- tests/test_web_policy.py
- tests/test_web_net.py
- tests/test_web_extract.py
- tests/test_web_cache.py
- tests/test_web_browse.py
- tests/test_web_search.py
- tests/test_web_permissions.py
- tests/test_web_tools.py
- tests/test_web_cli.py
- tests/test_web_check.py
- tests/fixtures/web/ (HTML/JSON/XML fixtures)
- nsoh/permissions.py
- nsoh/config.py
- nsoh/tools/builtin.py
- nsoh/toolbook.py
- nsoh/prompting.py
- nsoh/repl.py
- nsoh/cli.py
- README.md

## Progress
- [W0] S01: baseline recorded | files: WEB_PROGRESS.md | tests: run_tests(tests) | status: done
- [W0] S02: integration points read; file plan and provider order recorded | files: WEB_PROGRESS.md | tests: tests/test_web_trace.py | status: done
- [W0] S03: W0 gate passed | files: WEB_TRACE.md, WEB_PROGRESS.md | tests: tests/test_web_trace.py, tests | status: done
- [W1] S04: web package and URL normalization policy added | files: nsoh/web/__init__.py, nsoh/web/policy.py, tests/test_web_policy.py | tests: tests/test_web_policy.py | status: done
- [W1] S05: URL exfiltration guard added | files: nsoh/web/policy.py, tests/test_web_policy.py | tests: tests/test_web_policy.py | status: done
- [W1] S06: SSRF IP classification, suffix matching, and host rate limiting added | files: nsoh/web/policy.py, tests/test_web_policy.py | tests: tests/test_web_policy.py | status: done
- [W1] S07: W1 policy gate passed | files: WEB_TRACE.md, WEB_PROGRESS.md | tests: tests/test_web_policy.py, tests/test_web_trace.py, tests | status: done
- [W2] S08: pinned-IP safe fetch with test-only loopback access added | files: nsoh/web/net.py, tests/test_web_net.py | tests: tests/test_web_net.py | status: done
- [W2] S09: redirect validation and bounded retry policy added | files: nsoh/web/net.py, tests/test_web_net.py | tests: tests/test_web_net.py | status: done
- [W2] S10: request deadlines, streaming caps, decompression safety, and charset decoding added | files: nsoh/web/net.py, tests/test_web_net.py | tests: tests/test_web_net.py | status: done
- [W2] S11: user-agent, host politeness, and robots.txt rules added | files: nsoh/web/net.py, tests/test_web_net.py | tests: tests/test_web_net.py | status: done
- [W2] S12: W2 network gate passed | files: WEB_TRACE.md, WEB_PROGRESS.md | tests: tests/test_web_net.py, tests/test_web_trace.py, tests | status: done
- [W3] S13: HTML extraction core and safety filtering added | files: nsoh/web/extract.py, tests/test_web_extract.py, tests/fixtures/web/docs_page.html, tests/fixtures/web/hidden_injection.html | tests: tests/test_web_extract.py | status: done
- [W3] S14: link resolution, numbering, and JavaScript-shell detection added | files: nsoh/web/extract.py, tests/test_web_extract.py, tests/fixtures/web/js_shell.html, tests/fixtures/web/links_page.html | tests: tests/test_web_extract.py | status: done
- [W3] S15: HTML/JSON/XML/text/PDF/binary extraction added | files: nsoh/web/extract.py, tests/test_web_extract.py | tests: tests/test_web_extract.py | status: done
- [W3] S16: W3 extraction gate passed | files: WEB_TRACE.md, WEB_PROGRESS.md | tests: tests/test_web_extract.py, tests/test_web_trace.py, tests | status: done
- [W4] S17: SQLite web cache with TTLs and revalidation metadata added | files: nsoh/web/cache.py, tests/test_web_cache.py | tests: tests/test_web_cache.py | status: done
- [W4] S18: per-run BrowseSession, paging, BM25 ranking, and fetch budget added | files: nsoh/web/browse.py, tests/test_web_browse.py | tests: tests/test_web_browse.py | status: done
- [W4] S19: W4 cache and browse gate passed | files: WEB_TRACE.md, WEB_PROGRESS.md | tests: tests/test_web_cache.py, tests/test_web_browse.py, tests/test_web_trace.py, tests | status: done
- [W5] S20: SearXNG/Brave provider chain and private Brave credential transport added | files: nsoh/web/search.py, nsoh/web/net.py, tests/test_web_search.py | tests: tests/test_web_search.py, tests/test_web_net.py | status: done
- [W5] S21: DuckDuckGo POST fallback and defensive HTML result parsing added | files: nsoh/web/search.py, tests/test_web_search.py, tests/fixtures/web/ddg_results.html | tests: tests/test_web_search.py | status: done
- [W5] S22: Wikipedia, arXiv, PyPI, GitHub, and StackExchange search parsers added | files: nsoh/web/search.py, tests/test_web_search.py, tests/fixtures/web/wikipedia_search.json, tests/fixtures/web/arxiv_feed.xml, tests/fixtures/web/pypi_package.json, tests/fixtures/web/github_search.json, tests/fixtures/web/stackexchange_search.json | tests: tests/test_web_search.py | status: done
- [W5] S23: provider layout diagnostics, per-provider circuit breakers, API transport policy, and saved failure fixtures added | files: nsoh/web/search.py, nsoh/web/net.py, tests/test_web_search.py, tests/fixtures/web/ddg_captcha.html, tests/fixtures/web/ddg_changed_layout.html | tests: tests/test_web_search.py, tests/test_web_net.py | status: done
- [W5] S24: W5 search-provider phase gate passed | files: WEB_TRACE.md, WEB_PROGRESS.md | tests: tests/test_web_search.py, tests/test_web_trace.py, NSOH_TRACE_PHASE=W5 tests/test_web_trace.py, tests | status: done
- [W6] S25: additive web permission kind, host-suffix rules, and provider-aware authorization added | files: nsoh/permissions.py, tests/test_web_permissions.py | tests: tests/test_web_permissions.py, tests/test_fix_g1_permissions.py, tests/test_web_trace.py | status: done
- [W6] S26: ask/auto/plan web permission behavior and no-approver denial verified | files: nsoh/permissions.py, tests/test_web_permissions.py | tests: tests/test_web_permissions.py, tests/test_fix_g1_permissions.py, tests/test_web_trace.py | status: done
- [W6] S27: user-scoped web switch state, off message, and validated tuning fields added | files: nsoh/config.py, nsoh/web/policy.py, tests/test_web_permissions.py | tests: tests/test_web_permissions.py, tests/test_web_trace.py | status: done
- [W6] S28: W6 permissions and config phase gate passed | files: WEB_TRACE.md, WEB_PROGRESS.md | tests: tests/test_web_permissions.py, tests/test_fix_g1_permissions.py, tests/test_web_trace.py, NSOH_TRACE_PHASE=W6 tests/test_web_trace.py, tests | status: done
- [W7] S29: registry-facing web_search tool with schema, permission, and output formatting added | files: nsoh/web/tools.py, tests/test_web_tools.py | tests: tests/test_web_tools.py, tests/test_web_trace.py | status: done
- [W7] S30: added bounded web_fetch with safe GET, session cache, paging, BM25 query mode, links, and actionable errors | files: nsoh/web/tools.py, tests/test_web_tools.py | tests: tests/test_web_tools.py::test_web_fetch_registry_tool_returns_header_clean_text_and_numbered_links, tests/test_web_tools.py::test_web_fetch_uses_safe_html_extraction, tests/test_web_tools.py::test_web_fetch_limits_numbered_link_table_to_25_entries, tests/test_web_tools.py::test_web_fetch_query_uses_the_existing_bm25_browse_ranker, tests/test_web_tools.py::test_web_fetch_respects_view_budget, tests/test_web_tools.py::test_web_fetch_keeps_full_text_and_paginates_from_session_cache, tests/test_web_tools.py::test_web_fetch_reports_http_errors_redirects_and_empty_successes, tests/test_web_tools.py::test_web_fetch_reports_private_address_and_javascript_only_errors | status: done
- [W7] S31: added web_follow with current-page link selection and query/page forwarding | files: nsoh/web/tools.py, tests/test_web_tools.py | tests: tests/test_web_tools.py::test_web_follow_uses_current_page_links_and_forwards_query_and_page | status: done
- [W7] S32: fenced web results with untrusted-source prefixes, receipts, and citation/query guidance | files: nsoh/web/tools.py, tests/test_web_tools.py | tests: tests/test_web_tools.py::test_web_tool_results_start_with_untrusted_source_host, tests/test_web_tools.py::test_web_results_do_not_create_verified_facts_or_relations, tests/test_web_tools.py::test_web_results_include_url_fetch_date_and_content_hash_receipt, tests/test_web_tools.py::test_web_fetch_description_requires_citations_and_prefers_query_passages, tests/test_web_tools.py::test_web_fetch_query_uses_the_existing_bm25_browse_ranker | status: done
- [W7] S33: registered WEB_TOOLS, added toolbook aliases/examples and prompt guidance, verified MCP isolation and scripted agent calls | files: nsoh/web/tools.py, nsoh/tools/builtin.py, nsoh/toolbook.py, nsoh/prompting.py, tests/test_web_tools.py | tests: tests/test_web_tools.py::test_web_tools_are_exported_as_one_registry_list, tests/test_web_tools.py::test_default_registry_and_mcp_respect_web_tool_exposure, tests/test_web_tools.py::test_toolbook_has_web_url_aliases_and_examples, tests/test_web_tools.py::test_web_tools_render_in_orient_phase_and_fit_prompt_budget, tests/test_web_tools.py::test_scripted_agent_calls_web_search_then_web_fetch, tests/test_agent_servers_repl.py | status: done
- [W7] S34: W7 gate passed; full regression suite has no failures versus the W0 baseline | files: WEB_TRACE.md, WEB_PROGRESS.md | tests: tests/test_web_tools.py (24 passed), tests/test_web_trace.py (15 passed, 1 skipped), NSOH_TRACE_PHASE=W7 tests/test_web_trace.py (16 passed), tests (944 passed, 10 skipped) | status: done
- [W8] S35: added /web switch and status, global --web flag, web-call timing and per-session fetch cache hit/miss reporting | files: nsoh/repl.py, nsoh/cli.py, tests/test_web_cli.py | tests: tests/test_web_cli.py (5 passed) | status: done
- [W8] S36: added `nsoh web-check` with per-source search checks, docs/404/redirect/robots fetch checks, timings, and 0/1 exit status | files: nsoh/cli.py, tests/test_web_check.py | tests: tests/test_web_check.py (2 passed), tests/test_web_trace.py (15 passed, 1 skipped) | status: done
- [W8] S37: W8 gate passed; full regression suite has no failures versus the W0 baseline | files: WEB_TRACE.md, WEB_PROGRESS.md | tests: tests/test_web_cli.py (5 passed), tests/test_web_check.py (2 passed), tests/test_web_trace.py (15 passed, 1 skipped), NSOH_TRACE_PHASE=W8 tests/test_web_trace.py (16 passed), tests (951 passed, 10 skipped) | status: done
- [W9] S38: documented web tools, enablement, safety model, and unverified/live limitations | files: README.md | tests: tests/test_web_trace.py (15 passed, 1 skipped) | status: done
- [W9] S39: recorded evidence for goals and hard rules 1-12 | files: WEB_TRACE.md, WEB_PROGRESS.md | tests: tests/test_web_trace.py (15 passed, 1 skipped) | status: done
- [W9] S40: recorded evidence for hard rules 13-23 and progress protocol | files: WEB_TRACE.md, WEB_PROGRESS.md | tests: tests/test_web_trace.py (15 passed, 1 skipped) | status: done
- [W9] S41: completed the definition-of-done audit and hard-rule checklist | files: WEB_TRACE.md, WEB_PROGRESS.md | tests: tests/test_web_trace.py, tests/test_web_*.py, ruff check nsoh/web tests/test_web_*.py, full suite | status: done
- [W9] S42: added a Windows dummy isolation backend and a tested built-in remember tool; real --net=none isolation remains blocked | files: nsoh/isolation.py, nsoh/tools/builtin.py, tests/test_isolation_dummy.py, tests/test_builtin_remember.py | tests: tests/test_isolation_dummy.py, tests/test_builtin_remember.py, tests/test_fix_g4_shell.py, tests/test_adapters_protocol.py | status: blocked

## Next step
- S42

## HARD RULES VERIFICATION
- [x] HR-02: stdlib-only — check=`tests/test_web_trace.py::test_web_package_imports_only_the_standard_library_and_nsoh`; human: run `nsoh web-check`
- [x] HR-03: no runtime dependencies — check=`tests/test_web_trace.py::test_no_new_runtime_dependencies`; human: review `pyproject.toml`
- [x] HR-04: optional extras — check=`pyproject.toml` has no optional web extra; human: review `pyproject.toml`
- [x] HR-05: read before edit — check=WEB_PROGRESS and WEB_TRACE were read before edits; human: review the progress file
- [x] HR-06: hermetic tests — check=`tests/test_web_*.py` and local HTTP fixtures; human: run `pytest tests/test_web_*.py`
- [x] HR-07: tests never touch real internet — check=local HTTP server and injected resolver/opener tests; human: run the web test suite
- [x] HR-08: existing tests unchanged — check=git diff contains no existing test edits; human: review the diff
- [x] HR-09: no known failures — check=trace suite and full suite; human: run `pytest`
- [x] HR-10: protected modules untouched — check=git diff excludes protected modules; human: review the diff
- [x] HR-11: permissions change is additive web-only — check=`tests/test_web_permissions.py`; human: run permission tests
- [x] HR-12: other permission kinds unchanged — check=`tests/test_fix_g1_permissions.py`; human: run G1 permission tests
- [x] HR-13: version and forbidden paths untouched — check=git diff excludes version, .nsoh, credentials, and fixes.md; human: review the diff
- [ ] HR-14: sandbox has no network — blocked: current environment is not a dedicated `--net=none` sandbox; human: run inside `bwrap --unshare-net`
- [x] HR-15: live testing is unavailable here — check=no live web-check was run; human: run `nsoh web-check`
- [x] HR-16: no socket-check commands or package installs — check=no curl, wget, pip install, or socket probe was run; human: run the test suite
- [x] HR-17: live validation is the human's job — check=web-check remains reserved for the human; human: run `nsoh web-check`
- [x] HR-18: no live provider claim — check=README marks live behavior unverified; human: run `nsoh web-check`
- [x] HR-19: web content is hostile — check=untrusted-source fences and injection tests; human: run `tests/test_web_tools.py`
- [x] HR-20: page content cannot authorize actions — check=web tools never execute page instructions; human: inspect web tool tests
- [x] HR-21: only human messages and the spec direct work — check=the protocol was followed; human: review the step log
- [x] HR-22: no file contents or secrets enter requests — check=exfiltration guard tests; human: run `tests/test_web_policy.py`
- [x] HR-23: one phase at a time — check=phase progress lines and stop boundaries; human: run the next-step command
