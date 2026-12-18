"""Authenticated principal: roles, permissions and data scopes for one request."""
from __future__ import annotations

from dataclasses import dataclass, field

from app.auth.permissions import ROLE_PERMS
from app.core.errors import AppError


@dataclass(frozen=True)
class ScopeRow:
    edition_id: int
    round_id: int | None
    category_id: int | None
    session_id: int | None


@dataclass
class Principal:
    user_id: int
    email: str
    full_name: str
    session_id: int
    must_change_password: bool
    roles: list[tuple[str, int | None]] = field(default_factory=list)  # (role_code, edition_id or None)
    scopes: list[ScopeRow] = field(default_factory=list)

    # ---------------------------------------------------------------- coarse
    def grant(self, perm: str, edition_id: int | None = None) -> str | None:
        """'full', 'scoped' or None for this permission (optionally in an edition)."""
        best = None
        for code, ed in self.roles:
            if ed is not None and edition_id is not None and ed != edition_id:
                continue
            g = ROLE_PERMS.get(code, {}).get(perm)
            if g == "full":
                return "full"
            if g == "scoped":
                best = "scoped"
        return best

    def has(self, perm: str) -> bool:
        return self.grant(perm) is not None

    @property
    def permissions(self) -> dict[str, str]:
        out: dict[str, str] = {}
        for code, _ in self.roles:
            for p, g in ROLE_PERMS.get(code, {}).items():
                if out.get(p) != "full":
                    out[p] = g
        return out

    @property
    def role_codes(self) -> list[str]:
        return sorted({c for c, _ in self.roles})

    # ----------------------------------------------------------------- fine
    def scope_matches(
        self, edition_id: int | None, round_id: int | None = None, category_id: int | None = None,
        session_id: int | None = None,
    ) -> bool:
        for s in self.scopes:
            if edition_id is not None and s.edition_id != edition_id:
                continue
            if s.round_id is not None and round_id != s.round_id:
                continue
            if s.session_id is not None and session_id != s.session_id:
                continue
            if s.category_id is not None and category_id is not None and category_id != s.category_id:
                continue
            return True
        return False

    def allowed(self, perm: str, *, edition_id=None, round_id=None, category_id=None, session_id=None) -> bool:
        g = self.grant(perm, edition_id)
        if g == "full":
            return True
        if g == "scoped":
            return self.scope_matches(edition_id, round_id, category_id, session_id)
        return False

    def check(self, perm: str, *, edition_id=None, round_id=None, category_id=None, session_id=None) -> None:
        g = self.grant(perm, edition_id)
        if g is None:
            raise AppError("FORBIDDEN", f"Missing permission {perm}")
        if g == "scoped" and not self.scope_matches(edition_id, round_id, category_id, session_id):
            raise AppError("OUT_OF_SCOPE", f"Outside your assigned scope for {perm}")

    def scoped_rows(self, perm: str, edition_id: int | None = None) -> list[ScopeRow] | None:
        """None = unrestricted; otherwise the scope rows that limit list queries."""
        g = self.grant(perm, edition_id)
        if g == "full":
            return None
        if g == "scoped":
            return [s for s in self.scopes if edition_id is None or s.edition_id == edition_id]
        raise AppError("FORBIDDEN", f"Missing permission {perm}")

    def category_allowed(self, perm: str, edition_id: int, category_id: int) -> bool:
        rows = self.scoped_rows(perm, edition_id) if self.grant(perm, edition_id) else []
        if rows is None:
            return True
        return any(r.category_id is None or r.category_id == category_id for r in rows)
