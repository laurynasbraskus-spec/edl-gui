"""Shared by the simulated and the real backend."""


class BackendError(Exception):
    """The operation failed. The message is shown to the user, so quote the device."""

    def __init__(self, message, fatal=False):
        super().__init__(message)
        self.fatal = fatal  # the session cannot be trusted any more
