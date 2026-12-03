"""Write guard applied to every mutating request the server sends.

The policy is a local JSON file named by the ``ONSHAPE_MCP_POLICY`` environment
variable. When the variable is set, mutations are denied unless the policy
allows them (an unreadable or invalid file denies everything). When it is not
set, no policy is applied; tools that require a policy refuse to run.

Policy format::

    {
      "writable":  [{"document": "<id>", "workspace": "<id>", "elements": ["<id>"]}],
      "create_in": [{"document": "<id>", "workspace": "<id>"}],
      "protected": ["<element id>"]
    }

``protected`` always wins: no mutating request may mention such an id anywhere.
This guards against mistakes and misuse of server tools. It is not a security
boundary against someone who can edit the policy file or use other credentials.
"""

from __future__ import annotations

import json
import os
import re
from typing import Any, Optional

POLICY_ENV = "ONSHAPE_MCP_POLICY"

_API = r"^/api(?:/v\d+)?"
_ID = r"[0-9a-fA-F]{24}"
# POSTs that only evaluate and never persist anything.
_READ_ONLY_POSTS = (
    re.compile(_API + rf"/partstudios/d/{_ID}/[wvm]/{_ID}/e/{_ID}/featurescript$"),
)
_ELEMENT_WRITES = (
    re.compile(
        _API + rf"/partstudios/d/(?P<d>{_ID})/w/(?P<w>{_ID})/e/(?P<e>{_ID})"
        rf"/features(?:/featureid/[^/]+)?$"
    ),
    re.compile(
        _API + rf"/assemblies/d/(?P<d>{_ID})/w/(?P<w>{_ID})/e/(?P<e>{_ID})"
        r"/(?:features(?:/featureid/[^/]+)?|instances|occurrencetransforms|transformedinstances)$"
    ),
    re.compile(_API + rf"/variables/d/(?P<d>{_ID})/w/(?P<w>{_ID})/e/(?P<e>{_ID})/variables$"),
)
_ELEMENT_DELETES = (
    re.compile(
        _API + rf"/(?:partstudios|assemblies)/d/(?P<d>{_ID})/w/(?P<w>{_ID})/e/(?P<e>{_ID})"
        r"/features/featureid/[^/]+$"
    ),
)
_ELEMENT_CREATES = (
    re.compile(_API + rf"/(?:partstudios|assemblies)/d/(?P<d>{_ID})/w/(?P<w>{_ID})$"),
    re.compile(_API + rf"/variables/d/(?P<d>{_ID})/w/(?P<w>{_ID})/variablestudio$"),
)


class PolicyError(PermissionError):
    """A mutating request was refused before being sent."""


class WritePolicy:
    def __init__(
        self,
        writable: set[tuple[str, str, str]],
        create_in: set[tuple[str, str]],
        protected: set[str],
        error: Optional[str] = None,
    ):
        self.writable = writable
        self.create_in = create_in
        self.protected = protected
        self.error = error

    @classmethod
    def from_mapping(cls, data: dict[str, Any]) -> "WritePolicy":
        writable = {
            (item["document"], item["workspace"], element)
            for item in data.get("writable", [])
            for element in item["elements"]
        }
        create_in = {(item["document"], item["workspace"]) for item in data.get("create_in", [])}
        protected = set(data.get("protected", []))
        for value in protected | {e for _, _, e in writable}:
            if not isinstance(value, str) or not re.fullmatch(_ID, value):
                raise ValueError(f"not a 24-character element id: {value!r}")
        return cls(writable, create_in, protected)

    @classmethod
    def from_environment(cls) -> Optional["WritePolicy"]:
        path = os.environ.get(POLICY_ENV)
        if not path:
            return None
        try:
            with open(path, encoding="utf-8") as handle:
                return cls.from_mapping(json.load(handle))
        except (OSError, ValueError, KeyError, TypeError) as exc:
            return cls(set(), set(), set(), error=f"invalid policy file: {type(exc).__name__}")

    def mentions_protected(self, *values: Any) -> Optional[str]:
        blob = json.dumps(values, default=str)
        return next((p for p in sorted(self.protected) if p in blob), None)

    def check_writable(self, document: str, workspace: str, element: str) -> None:
        self._check_loaded()
        if element in self.protected:
            raise PolicyError(f"write refused: element {element} is protected")
        if (document, workspace, element) not in self.writable:
            raise PolicyError(f"write refused: element {element} is not writable under the policy")

    def check_request(self, method: str, path: str, body: Any = None, params: Any = None) -> None:
        """Raise PolicyError unless this request is allowed."""
        method = method.upper()
        if method == "POST" and any(p.match(path) for p in _READ_ONLY_POSTS):
            return
        self._check_loaded()
        hit = self.mentions_protected(path, body, params)
        if hit:
            raise PolicyError(f"write refused: request mentions protected element {hit}")
        patterns = _ELEMENT_DELETES if method == "DELETE" else _ELEMENT_WRITES
        for pattern in patterns:
            match = pattern.match(path)
            if match:
                self.check_writable(match["d"], match["w"], match["e"])
                return
        if method == "POST":
            for pattern in _ELEMENT_CREATES:
                match = pattern.match(path)
                if match and (match["d"], match["w"]) in self.create_in:
                    return
        raise PolicyError(f"write refused: {method} {path} is not an allowed operation")

    def record_created(self, path: str, response: Any) -> None:
        """Elements this server creates become writable for the rest of the session."""
        for pattern in _ELEMENT_CREATES:
            match = pattern.match(path)
            if match and isinstance(response, dict):
                element = response.get("id")
                if isinstance(element, str) and re.fullmatch(_ID, element):
                    self.writable.add((match["d"], match["w"], element))

    def _check_loaded(self) -> None:
        if self.error:
            raise PolicyError(f"write refused: {self.error}")
