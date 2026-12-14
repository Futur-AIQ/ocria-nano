class DocumentError(Exception):
    """The document itself cannot be processed, so trying again would not help.

    `message` is shown to the client: it must not contain paths, library output or document text.
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class EngineError(Exception):
    """The OCR engine failed for a reason that may be temporary, so the job can be retried."""
