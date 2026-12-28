from drf_spectacular.openapi import AutoSchema


class OvenaAutoSchema(AutoSchema):
    """
    Disambiguates operationIds for dual-mounted routes that share a view with
    and without a scoping path parameter (e.g. `{branch_id}` or `{period}`).
    """

    _DISAMBIGUATE_PARAMS = (
        ("{branch_id}", "by_branch"),
        ("{period}", "by_period"),
    )

    def get_operation_id(self) -> str:
        op_id = super().get_operation_id()
        for placeholder, suffix in self._DISAMBIGUATE_PARAMS:
            if placeholder in self.path and not op_id.endswith(f"_{suffix}"):
                return f"{op_id}_{suffix}"
        return op_id
