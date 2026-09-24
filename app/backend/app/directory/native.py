from pydantic import Field, UUID4

from .schemas import Contract, Operation, OperationPage

REQUIRED_PROTOCOL_VERSION = 3


class NativeOperation(Operation):
    submission_id: UUID4 | None = Field(default=None, repr=False)

    def public(self) -> Operation:
        return Operation.model_validate(self.model_dump(exclude={"submission_id"}))


class NativeOperationPage(Contract):
    items: list[NativeOperation]
    next_cursor: str | None = None

    def public(self) -> OperationPage:
        return OperationPage(items=[item.public() for item in self.items], next_cursor=self.next_cursor)
