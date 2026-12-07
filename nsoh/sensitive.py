"""Path-based exclusions for common local credentials and sensitive data."""
from __future__ import annotations

import fnmatch
from pathlib import PurePosixPath

DEFAULT_SENSITIVE_EXCLUDES = (
    ".git",
    ".env",
    ".env.*",
    ".aws",
    ".azure",
    ".ssh",
    ".kube",
    ".docker/config.json",
    ".config/gcloud",
    ".git-credentials",
    ".netrc",
    ".npmrc",
    ".pypirc",
    "id_rsa",
    "id_rsa.*",
    "id_ed25519",
    "id_ed25519.*",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "*.db",
    "*.sqlite*",
    "*credentials*.json",
    "*secret*.json",
    "token.json",
    "tokens.json",
)


def is_git_metadata_path(path) -> bool:
    """Return whether a workspace-relative or absolute path traverses a Git metadata directory."""
    raw = str(path).replace("\\", "/")
    while raw.startswith("./"):
        raw = raw[2:]
    return any(part.casefold() == ".git" for part in PurePosixPath(raw).parts)


def is_sensitive_path(path, patterns=DEFAULT_SENSITIVE_EXCLUDES) -> bool:
    """Match both a path and any of its parent components, case-insensitively."""
    raw = str(path).replace("\\", "/")
    while raw.startswith("./"):
        raw = raw[2:]
    parts = PurePosixPath(raw).parts
    normalized_patterns = tuple(str(pattern).replace("\\", "/").casefold() for pattern in patterns)
    for end in range(1, len(parts) + 1):
        component = parts[end - 1].casefold()
        prefix = "/".join(parts[:end]).casefold()
        if any(fnmatch.fnmatchcase(component, pattern) or fnmatch.fnmatchcase(prefix, pattern)
               for pattern in normalized_patterns):
            return True
    return False
