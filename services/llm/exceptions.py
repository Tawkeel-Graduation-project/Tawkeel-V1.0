"""Domain exceptions for LLM provider abstraction."""


class LLMError(Exception):
    """Base exception for all LLM-related failures.

    The exception text is for logs only. What a user may see is ``code``,
    ``message_ar`` and ``retryable`` (SCRUM-526); raw provider errors never
    reach a user.
    """

    code = "temporarily_unavailable"
    message_ar = "المساعد غير متاح مؤقتاً. حاول مرة أخرى بعد قليل."
    retryable = True


class LLMConfigurationError(LLMError):
    """Raised when the provider config is invalid or missing credentials."""

    code = "configuration_error"
    message_ar = "المساعد غير متاح حالياً بسبب خلل في الإعداد، ونعمل على إصلاحه."
    retryable = False


class ProviderAuthError(LLMConfigurationError):
    """The provider rejected the API key (HTTP 401/403). Never retried."""


class ModelUnverifiedError(LLMConfigurationError):
    """The key may not read models, so a health check can't tell if this one
    works. Neither healthy nor broken; never report it as healthy."""


class OutboundBlockedError(LLMConfigurationError):
    """Client text was not sent to an online model (no redaction filter)."""


class LLMProviderError(LLMError):
    """Raised when an LLM provider encounters an execution or runtime error."""


class ModelNotFoundError(LLMProviderError):
    """Raised when the requested model is not found or not supported."""

    code = "configuration_error"
    message_ar = LLMConfigurationError.message_ar
    retryable = False


class ProviderUnavailableError(LLMProviderError):
    """Raised when the provider endpoint is unreachable or timed out."""


class ProviderRefusalError(LLMProviderError):
    """The provider declined to generate content via its safety refusal field."""

    code = "answer_failed"
    message_ar = "تعذّر توليد إجابة لهذا الطلب."
    retryable = False

    def __init__(
        self,
        message: str = "Provider refused the request",
        *,
        usage=None,
        billable: bool = True,
    ) -> None:
        self.usage = usage
        self.billable = billable
        super().__init__(message)


class ProviderTimeoutError(ProviderUnavailableError):
    """The provider did not answer within ``LLM_TIMEOUT_SECONDS``."""

    code = "timeout"
    message_ar = "استغرق الرد وقتاً أطول من المعتاد. حاول مرة أخرى بعد قليل."


class ProviderRateLimitedError(ProviderUnavailableError):
    """The provider is rate limiting us (HTTP 429)."""

    code = "rate_limited"
    message_ar = "الخدمة مزدحمة حالياً. حاول مرة أخرى بعد دقيقة."


class InvalidPromptError(LLMError):
    """Raised when the prompt or message list is empty or malformed."""

    code = "invalid_request"
    message_ar = "تعذّر إرسال السؤال. أعد صياغته وحاول مرة أخرى."
    retryable = False


class OutputValidationError(LLMError):
    """Raised internally when model output fails JSON, schema, or semantic checks.

    ``kind`` is a ``FailureKind`` value from ``services.llm.structured`` and
    ``errors`` holds short, user-safe descriptions used to build repair prompts.
    Callers of ``generate_structured`` never see this exception.
    """

    def __init__(self, kind: str, errors: list[str]) -> None:
        self.kind = kind
        self.errors = list(errors)
        super().__init__(f"{kind}: {len(self.errors)} validation error(s)")


class BudgetExceededError(LLMError):
    """The spending guard refused a call before anything was sent (SCRUM-484).

    ``budget_exceeded``: the team's monthly budget is used up (HTTP 503, for
    everyone). ``user_limit_reached``: this user's tokens for today are used
    up (HTTP 429, for them only). ``retry_after_seconds``: until the next
    Cairo month or day.
    """

    BUDGET_EXCEEDED = "budget_exceeded"
    USER_LIMIT_REACHED = "user_limit_reached"
    MESSAGES_AR = {
        BUDGET_EXCEEDED: (
            "المساعد الذكي متوقف مؤقتاً لأنه بلغ حد الاستخدام لهذا الشهر. "
            "حاول مرة أخرى لاحقاً."
        ),
        USER_LIMIT_REACHED: (
            "لقد وصلت إلى الحد اليومي لاستخدام المساعد الذكي. يمكنك المتابعة غداً."
        ),
    }
    HTTP_STATUS = {BUDGET_EXCEEDED: 503, USER_LIMIT_REACHED: 429}
    retryable = False

    def __init__(self, code: str, retry_after_seconds: int | None = None) -> None:
        self.code = code
        self.message_ar = self.MESSAGES_AR[code]
        self.http_status = self.HTTP_STATUS[code]
        self.retry_after_seconds = retry_after_seconds
        super().__init__(code)
