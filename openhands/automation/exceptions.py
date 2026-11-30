"""Custom exceptions for the automation service.

These exceptions help distinguish between transient failures (which may
succeed on retry) and permanent failures (which should disable the automation).
"""


class PermanentDispatchError(Exception):
    """Base class for errors that indicate the automation is misconfigured.

    When raised, the automation should be disabled since retrying will not help.
    Examples: tarball URL doesn't exist, malformed configuration.

    These are distinct from transient errors like network timeouts or service
    unavailability, which may succeed on retry.
    """

    pass


class TarballNotFoundError(PermanentDispatchError):
    """The tarball could not be found - either the internal upload is missing
    or the external URL returns 404.

    This is a permanent error that warrants disabling the automation,
    since the configured tarball_path does not point to a valid resource.
    """

    pass


class ConcurrencyLimitReachedError(Exception):
    """The organization/workspace has reached its concurrent-sandbox limit.

    Unlike PermanentDispatchError this is a *transient*, org-level condition: a
    later run may succeed once a concurrent slot frees up. The run is marked
    SKIPPED (not FAILED) and the automation is left enabled.
    """

    pass


class DailySandboxLimitReachedError(Exception):
    """The user has reached their daily sandbox quota.

    Like the concurrency limit this is not a misconfiguration: retrying within
    the same UTC day cannot succeed (the quota resets at UTC midnight), so the
    run is marked SKIPPED (not FAILED) and the automation is left enabled.
    """

    pass


class LicenseLimitReachedError(Exception):
    """The install's license does not let this run start.

    An OpenHands Enterprise install without a valid license limits who can
    start conversations and how many, and refuses the run's sandbox. This is
    not a fault in the automation, and runs work again once the install has a
    license, so the run is marked SKIPPED (not FAILED) and the automation is
    left enabled.
    """

    pass


class SandboxProvisioningError(Exception):
    """A sandbox never became ready, so no automation code ran in it.

    The backend deletes the sandbox (best effort) before raising, so a retry
    with a fresh sandbox cannot duplicate any side effect.

    ``status`` is the last status the sandbox API reported, ``reason`` a
    user-safe summary of the runtime's ``status_detail`` (raw pod text can leak
    cluster internals), and ``timed_out`` whether the ready timeout expired
    while the sandbox was still starting.
    """

    def __init__(
        self,
        message: str,
        *,
        sandbox_id: str,
        status: str,
        reason: str | None = None,
        timed_out: bool = False,
    ) -> None:
        super().__init__(message)
        self.sandbox_id = sandbox_id
        self.status = status
        self.reason = reason
        self.timed_out = timed_out
        # Set by the dispatcher to the number of sandboxes tried.
        self.attempts = 1

    @property
    def code(self) -> str:
        if self.timed_out:
            return "sandbox_ready_timeout"
        return f"sandbox_{self.status.lower()}"


class AgentProfileSandboxError(Exception):
    """The run's sandbox cannot be started for its selected agent profile.

    The OpenHands API refused the profile (its code says why: not found in the
    organization, a reference it cannot resolve, a sandbox spec it may not
    use, ...), cannot start a sandbox for a profile at all, or started one for
    another profile. Final for this run: starting the sandbox on another spec
    would run the profile in the wrong environment. ``sandbox_id`` is set only
    for a sandbox that was started and could not be deleted.
    """

    def __init__(
        self,
        message: str,
        *,
        code: str,
        status_code: int | None = None,
        sandbox_id: str | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code
        self.sandbox_id = sandbox_id


class ConversationStartUnavailable(Exception):
    """The OpenHands API cannot start a conversation in a run's sandbox.

    An older app server has no such route or rejects the request body. The run
    keeps the previous behavior: the runner creates its own conversation.
    """

    def __init__(self, message: str, *, status_code: int) -> None:
        super().__init__(message)
        self.status_code = status_code


class ConversationStartError(Exception):
    """The OpenHands API did not start the run's conversation as requested.

    ``transient`` marks failures a later run may not meet (a start task that
    never finished). A refusal, a failed start task or a launch from a profile
    other than the requested one is final for this run.
    """

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        transient: bool = False,
        code: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.transient = transient
        self.code = code
