from __future__ import annotations

from dataclasses import dataclass
import re
from uuid import UUID

from fastapi import HTTPException

from ..auth import CurrentUser
from ..brew.gateway import Gateway, ProviderError
from ..config import Settings
from ..request_budget import BudgetExceeded, current_budget
from .client import AgentError

OPERATOR_ROLE = "directory_operator"


@dataclass(frozen=True)
class DirectoryActor:
    user: CurrentUser
    tenant_id: str
    object_id: str

    @property
    def id(self) -> str:
        return self.user.id

    @property
    def name(self) -> str:
        return self.user.display_name[:200]

    @property
    def is_operator(self) -> bool:
        return OPERATOR_ROLE in self.user.roles

    @property
    def can_approve(self) -> bool:
        return self.user.is_admin

    @property
    def identity(self) -> str:
        return self.tenant_id + ":" + self.object_id


def canonical_sid(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(
        r"S-1-5-21-(?:0|[1-9][0-9]{0,9})-(?:0|[1-9][0-9]{0,9})-"
        r"(?:0|[1-9][0-9]{0,9})-(?:0|[1-9][0-9]{0,9})", value
    ) or any(int(part) > 4294967295 for part in value.split("-")[4:]):
        raise ValueError("Invalid canonical AD account SID")
    return value


class GraphIdentity:
    """Reuse the server app-token transport, not Brew's authorization or encryption."""

    def __init__(self, cfg: Settings):
        secret = cfg.entra_api_client_secret.get_secret_value()
        if not secret or not cfg.entra_api_client_id:
            raise HTTPException(503, "本人の AD アカウントを確認するサーバー設定が不足しています。")
        self.tenant_id = str(UUID(cfg.entra_tenant_id))
        self._gateway = Gateway(cfg.model_copy(update={
            "brew_graph_client_id": cfg.entra_api_client_id,
            "brew_graph_client_secret": secret,
        }), trust_env=False)

    def sid(self, actor: DirectoryActor) -> str:
        if actor.tenant_id != self.tenant_id:
            raise HTTPException(403, "このテナントのユーザー認証が必要です。")
        try:
            profile = self._gateway._request(
                "GET", "users/" + str(UUID(actor.object_id)), "directory_identity", missing=True,
                budget=current_budget(),
                params={"$select": "id,accountEnabled,onPremisesSyncEnabled,onPremisesSecurityIdentifier"},
            )
        except BudgetExceeded:
            raise AgentError(503, "read_budget_exhausted") from None
        except ProviderError:
            budget = current_budget()
            if budget is not None:
                try:
                    budget.remaining()
                except BudgetExceeded:
                    raise AgentError(503, "read_budget_exhausted") from None
            raise HTTPException(503, "本人の AD アカウントを確認できません。時間を置いて再度お試しください。") from None
        try:
            if (not isinstance(profile, dict) or str(UUID(profile["id"])) != actor.object_id
                    or profile.get("accountEnabled") is not True
                    or profile.get("onPremisesSyncEnabled") is not True):
                raise ValueError()
            return canonical_sid(profile["onPremisesSecurityIdentifier"])
        except (ValueError, TypeError, KeyError, AttributeError):
            raise HTTPException(403, "有効な同期済み AD アカウントとの本人対応を確認できません。") from None
