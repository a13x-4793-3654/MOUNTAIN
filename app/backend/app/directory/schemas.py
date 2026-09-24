from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator


AttributeName = Annotated[str, Field(pattern=r"^[A-Za-z][A-Za-z0-9-]{0,255}$")]
DirectoryVersion = Annotated[
    str, Field(max_length=4096, pattern=r"^dv1\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]{43}$")
]
AttributeSyntax = Literal[
    "text", "boolean", "integer", "large_integer", "time", "dn", "oid",
    "binary", "security_descriptor", "dn_binary", "dn_string", "sid",
]


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid")


class DirectoryStatus(Contract):
    enabled: bool
    available: bool
    message: str
    active_domain_controller: str | None = None
    failover_enabled: bool = False
    degraded: bool = False
    protocol_version: int = Field(default=1, ge=1)


class UserSummary(Contract):
    id: UUID
    dn: str
    account_name: str
    display_name: str
    user_principal_name: str | None = None


class UserPage(Contract):
    items: list[UserSummary]
    next_cursor: str | None = None


class DirectoryAttribute(Contract):
    name: AttributeName
    syntax: AttributeSyntax
    single_valued: bool
    writable: bool
    required: bool = False
    range_lower: int | None = None
    range_upper: int | None = None
    values: list[str]
    value_state: Literal["present", "absent", "write_only"]
    special_action: Literal["password", "rename", "move"] | None = None
    readonly_reason: str | None = None
    security_descriptor_flags: int | None = None


class UserDetail(UserSummary):
    version: DirectoryVersion
    attributes: list[DirectoryAttribute]
    domain_controller: str | None = None


class AttributeChange(Contract):
    name: AttributeName
    # LDAP numbers remain strings so 64-bit attributes round-trip through JavaScript.
    values: list[Annotated[str, Field(max_length=1_048_576)]] = Field(max_length=5000)
    security_descriptor_flags: int | None = Field(default=None, ge=1, le=15)


class Confirmed(Contract):
    confirmed: Literal[True]

    @field_validator("confirmed", mode="before")
    @classmethod
    def explicitly_confirmed(cls, value):
        if value is not True:
            raise ValueError("Explicit confirmation is required.")
        return value


class Mutation(Confirmed):
    operation_id: UUID
    expected_version: DirectoryVersion


class UpdateAttributes(Mutation):
    changes: list[AttributeChange] = Field(min_length=1, max_length=200)

    @model_validator(mode="after")
    def unique_attributes(self):
        names = [change.name.casefold() for change in self.changes]
        if len(names) != len(set(names)):
            raise ValueError("An attribute can only appear once in a change request.")
        return self


class ResetPassword(Mutation):
    pass


class ChangeOwnPassword(Mutation):
    current_password: SecretStr = Field(min_length=1, max_length=256)
    new_password: SecretStr = Field(min_length=1, max_length=256)
    new_password_confirmation: SecretStr = Field(min_length=1, max_length=256)

    @model_validator(mode="after")
    def matching_passwords(self):
        if self.new_password.get_secret_value() != self.new_password_confirmation.get_secret_value():
            raise ValueError("Password confirmation must match exactly.")
        return self


class RenameUser(Mutation):
    new_name: str | None = Field(default=None, min_length=1, max_length=256)
    new_parent_dn: str | None = Field(default=None, min_length=1, max_length=2048)

    @model_validator(mode="after")
    def has_destination(self):
        if self.new_name is None and self.new_parent_dn is None:
            raise ValueError("A new name or destination is required.")
        return self


class Operation(Contract):
    operation_id: UUID
    user_id: UUID
    actor_id: UUID
    action: Literal["attributes", "password", "password_change", "rename"]
    status: Literal["pending", "succeeded", "failed", "unknown"]
    attribute_names: list[str]
    started_at: str
    completed_at: str | None = None
    code: str | None = None
    message: str
    domain_controller: str | None = None
    approval_request_id: UUID | None = None
    requester_id: UUID | None = None
    approver_id: UUID | None = None


class OperationPage(Contract):
    items: list[Operation]
    next_cursor: str | None = None


class DirectoryAccess(Contract):
    enabled: bool
    can_self_service: bool
    is_operator: bool
    can_approve: bool


class OwnUser(UserSummary):
    version: DirectoryVersion
    domain_controller: str | None = None


class AttributePreview(Contract):
    user: UserDetail
    changes: list[AttributeChange] = Field(min_length=1, max_length=200)
    baseline_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    requires_approval: bool


class ApprovalProposal(UpdateAttributes):
    reason: str | None = Field(default=None, max_length=2000)


ApprovalState = Literal[
    "pending", "processing", "succeeded", "failed", "unknown",
    "rejected", "cancelled", "stale", "expired",
]


class ApprovalRequest(Contract):
    id: UUID
    user: UserSummary
    requested_by: UUID
    requested_by_name: str
    approved_by: UUID | None = None
    approved_by_name: str | None = None
    requested_at: str
    expires_at: str
    approved_at: str | None = None
    completed_at: str | None = None
    status: ApprovalState
    changes: list[AttributeChange]
    reason: str | None = None
    message: str
    domain_controller: str | None = None
    operation: Operation | None = None


class ApprovalPage(Contract):
    items: list[ApprovalRequest]
    next_cursor: str | None = None


class EmptyBody(Contract):
    pass


class ApproveRequest(Confirmed):
    review_token: SecretStr = Field(min_length=32, max_length=512)


class RejectRequest(Contract):
    reason: str | None = Field(default=None, max_length=2000)


class ApprovalReview(Contract):
    request: ApprovalRequest
    preview: AttributePreview
    can_approve: bool
    review_token: str | None = Field(default=None, repr=False)
    review_expires_at: str | None = None


class PasswordResetResult(Contract):
    operation: Operation
    password_reveal_available: bool
    reveal_expires_at: str | None = None


class RevealPassword(Confirmed):
    pass


class RevealedPassword(Contract):
    operation_id: UUID
    temporary_password: str = Field(repr=False)
