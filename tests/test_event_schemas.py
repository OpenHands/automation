"""Tests for event schema parsing and trigger matching."""

import pytest

from openhands.automation.event_schemas import (
    parse_event,
)
from openhands.automation.event_schemas.azure_devops import AzureDevOpsEvent
from openhands.automation.event_schemas.bitbucket_data_center import (
    BitbucketDataCenterEvent,
)
from openhands.automation.event_schemas.detection import EventTypeDetector
from openhands.automation.event_schemas.github import (
    GITHUB_DETECTION_RULES,
    MAX_DIFF_HUNK_CHARS,
    CheckRunPayload,
    CheckRunSuite,
    CheckSuitePayload,
    IssueCommentPayload,
    IssuesPayload,
    PullRequestPayload,
    PullRequestReviewCommentPayload,
    PullRequestReviewPayload,
    PushPayload,
    ReleasePayload,
    StatusPayload,
    WorkflowRunPayload,
    detect_github_event_type,
    parse_github_event_auto,
)
from openhands.automation.event_schemas.jira_dc import JiraDcEvent
from openhands.automation.schemas import EventTrigger
from openhands.automation.trigger_matcher import matches_trigger


class TestGitHubEventParsing:
    """Tests for GitHub event parsing with auto-detection."""

    def test_parse_pull_request_opened(self):
        """Parse pull_request.opened event via auto-detection."""
        payload = {
            "action": "opened",
            "number": 42,
            "pull_request": {
                "id": 1,
                "number": 42,
                "title": "Test PR",
                "state": "open",
                "draft": False,
                "merged": False,
                "head": {"ref": "feature/test", "sha": "abc123"},
                "base": {"ref": "main", "sha": "def456"},
                "user": {"id": 1, "login": "testuser"},
            },
            "repository": {
                "id": 123,
                "name": "test-repo",
                "full_name": "org/test-repo",
                "private": False,
            },
            "sender": {"id": 1, "login": "testuser"},
        }

        event = parse_event("github", payload)

        assert isinstance(event, PullRequestPayload)
        assert event.event_key == "pull_request.opened"
        assert event.source == "github"
        assert event.action == "opened"
        assert event.pull_request.number == 42

    def test_parse_push_event(self):
        """Parse push event via auto-detection."""
        payload = {
            "ref": "refs/heads/main",
            "before": "abc123",
            "after": "def456",
            "commits": [
                {
                    "id": "def456",
                    "message": "Test commit",
                    "author": {"name": "Test", "email": "test@example.com"},
                }
            ],
            "repository": {
                "id": 123,
                "name": "test-repo",
                "full_name": "org/test-repo",
                "private": False,
            },
            "sender": {"id": 1, "login": "testuser"},
        }

        event = parse_event("github", payload)

        assert isinstance(event, PushPayload)
        assert event.event_key == "push"
        assert event.ref == "refs/heads/main"

    def test_parse_issues_event(self):
        """Parse issues.opened event via auto-detection."""
        payload = {
            "action": "opened",
            "issue": {
                "id": 1,
                "number": 10,
                "title": "Bug report",
                "state": "open",
                "user": {"id": 1, "login": "testuser"},
            },
            "repository": {
                "id": 123,
                "name": "test-repo",
                "full_name": "org/test-repo",
                "private": False,
            },
            "sender": {"id": 1, "login": "testuser"},
        }

        event = parse_event("github", payload)

        assert isinstance(event, IssuesPayload)
        assert event.event_key == "issues.opened"
        assert event.issue.number == 10

    def test_parse_issue_comment_event(self):
        """Parse issue_comment.created event via auto-detection."""
        payload = {
            "action": "created",
            "comment": {
                "id": 1,
                "body": "Test comment",
                "user": {"id": 1, "login": "testuser"},
            },
            "issue": {
                "id": 1,
                "number": 10,
                "title": "Bug report",
                "state": "open",
                "user": {"id": 1, "login": "testuser"},
            },
            "repository": {
                "id": 123,
                "name": "test-repo",
                "full_name": "org/test-repo",
                "private": False,
            },
            "sender": {"id": 1, "login": "testuser"},
        }

        event = parse_event("github", payload)

        assert isinstance(event, IssueCommentPayload)
        assert event.event_key == "issue_comment.created"
        assert event.comment.body == "Test comment"

    def test_parse_release_event(self):
        """Parse release.published event via auto-detection."""
        payload = {
            "action": "published",
            "release": {
                "tag_name": "v1.0.0",
                "name": "Version 1.0.0",
                "draft": False,
                "prerelease": False,
            },
            "repository": {
                "id": 123,
                "name": "test-repo",
                "full_name": "org/test-repo",
                "private": False,
            },
            "sender": {"id": 1, "login": "testuser"},
        }

        event = parse_event("github", payload)

        assert isinstance(event, ReleasePayload)
        assert event.event_key == "release.published"
        assert event.release.tag_name == "v1.0.0"

    def test_parse_unknown_payload_raises(self):
        """Unknown payload structure should raise ValueError."""
        payload = {
            "unknown_key": "test",
            "repository": {
                "id": 123,
                "name": "test-repo",
                "full_name": "org/test-repo",
                "private": False,
            },
            "sender": {"id": 1, "login": "testuser"},
        }

        with pytest.raises(ValueError, match="Cannot detect github event type"):
            parse_event("github", payload)


class TestTriggerMatching:
    """Tests for trigger matching using JMESPath filters."""

    def _pr_payload(
        self, action: str = "opened", repo: str = "org/test-repo", branch: str = "main"
    ) -> dict:
        """Create a PR payload dict."""
        return {
            "action": action,
            "number": 42,
            "pull_request": {
                "id": 1,
                "number": 42,
                "title": "Test PR",
                "state": "open",
                "draft": False,
                "merged": False,
                "head": {"ref": "feature/test", "sha": "abc123"},
                "base": {"ref": branch, "sha": "def456"},
                "labels": [{"name": "bug"}, {"name": "help-wanted"}],
                "user": {"id": 1, "login": "testuser"},
            },
            "repository": {
                "id": 123,
                "name": repo.split("/")[1],
                "full_name": repo,
                "private": False,
            },
            "sender": {"id": 1, "login": "testuser"},
        }

    def _push_payload(self, repo: str = "org/test-repo", branch: str = "main") -> dict:
        """Create a push payload dict."""
        return {
            "ref": f"refs/heads/{branch}",
            "before": "abc123",
            "after": "def456",
            "commits": [],
            "repository": {
                "id": 123,
                "name": repo.split("/")[1],
                "full_name": repo,
                "private": False,
            },
            "sender": {"id": 1, "login": "testuser"},
        }

    def _comment_payload(self, body: str, repo: str = "org/test-repo") -> dict:
        """Create an issue_comment payload dict."""
        return {
            "action": "created",
            "comment": {
                "id": 1,
                "body": body,
                "user": {"id": 1, "login": "testuser"},
            },
            "issue": {
                "number": 10,
                "title": "Test issue",
                "state": "open",
                "labels": [{"name": "bug"}],
                "user": {"id": 1, "login": "testuser"},
            },
            "repository": {
                "id": 123,
                "name": "test-repo",
                "full_name": repo,
                "private": False,
            },
            "sender": {"id": 1, "login": "testuser"},
        }

    def _workflow_run_payload(
        self, action: str = "completed", conclusion: str | None = "success"
    ) -> dict:
        """Create a workflow_run payload dict."""
        return {
            "action": action,
            "workflow_run": {
                "id": 289782451,
                "name": "CI",
                "path": ".github/workflows/ci.yml",
                "head_branch": "main",
                "head_sha": "3484a3fb816e0859fd6e1cea078d76385ff50625",
                "event": "push",
                "status": "completed" if action == "completed" else "queued",
                "conclusion": conclusion,
                "run_number": 163,
                "run_attempt": 1,
                "workflow_id": 2823525,
                "html_url": "https://github.com/org/test-repo/actions/runs/289782451",
                "pull_requests": [],
            },
            "workflow": {
                "id": 2823525,
                "name": "CI",
                "path": ".github/workflows/ci.yml",
            },
            "repository": {
                "id": 123,
                "name": "test-repo",
                "full_name": "org/test-repo",
                "private": False,
            },
            "sender": {"id": 1, "login": "testuser"},
        }

    def test_exact_event_key_match(self):
        """Exact event key should match."""
        payload = self._pr_payload(action="opened")
        trigger = EventTrigger(source="github", on="pull_request.opened")

        assert (
            matches_trigger(trigger, "github", "pull_request.opened", payload) is True
        )
        assert (
            matches_trigger(trigger, "github", "pull_request.closed", payload) is False
        )

    def test_wildcard_event_key_match(self):
        """Wildcard event key should match."""
        payload = self._pr_payload(action="opened")
        trigger_match = EventTrigger(source="github", on="pull_request.*")
        trigger_nomatch = EventTrigger(source="github", on="issues.*")

        assert (
            matches_trigger(trigger_match, "github", "pull_request.opened", payload)
            is True
        )
        assert (
            matches_trigger(trigger_nomatch, "github", "pull_request.opened", payload)
            is False
        )

    def test_multiple_event_keys(self):
        """Should match if any event key matches."""
        payload = self._pr_payload(action="opened")
        trigger = EventTrigger(source="github", on=["push", "pull_request.opened"])

        assert (
            matches_trigger(trigger, "github", "pull_request.opened", payload) is True
        )
        assert matches_trigger(trigger, "github", "issues.opened", payload) is False

    def test_workflow_run_failure_filter_excludes_other_runs(self):
        """A CI-remediation trigger fires for failed runs only."""
        trigger = EventTrigger(
            source="github",
            on="workflow_run.completed",
            filter="workflow_run.conclusion == 'failure'",
        )
        failed = self._workflow_run_payload(conclusion="failure")
        succeeded = self._workflow_run_payload(conclusion="success")
        requested = self._workflow_run_payload(action="requested", conclusion=None)

        assert matches_trigger(trigger, "github", "workflow_run.completed", failed)
        assert not matches_trigger(
            trigger, "github", "workflow_run.completed", succeeded
        )
        assert not matches_trigger(
            trigger, "github", "workflow_run.requested", requested
        )

    def test_source_mismatch(self):
        """Different source should not match."""
        payload = self._pr_payload()
        trigger = EventTrigger(source="gitlab", on="pull_request.opened")

        assert (
            matches_trigger(trigger, "github", "pull_request.opened", payload) is False
        )

    def test_repository_filter(self):
        """Repository filter using JMESPath."""
        payload = self._pr_payload(repo="org/test-repo")

        # Exact match
        trigger = EventTrigger(
            source="github",
            on="pull_request.opened",
            filter="repository.full_name == 'org/test-repo'",
        )
        assert (
            matches_trigger(trigger, "github", "pull_request.opened", payload) is True
        )

        # No match
        trigger = EventTrigger(
            source="github",
            on="pull_request.opened",
            filter="repository.full_name == 'other/repo'",
        )
        assert (
            matches_trigger(trigger, "github", "pull_request.opened", payload) is False
        )

        # Wildcard match using glob()
        trigger = EventTrigger(
            source="github",
            on="pull_request.opened",
            filter="glob(repository.full_name, 'org/*')",
        )
        assert (
            matches_trigger(trigger, "github", "pull_request.opened", payload) is True
        )

    def test_branch_filter_push(self):
        """Branch filter for push events using JMESPath."""
        payload = self._push_payload(branch="main")

        # Exact match
        trigger = EventTrigger(
            source="github",
            on="push",
            filter="ref == 'refs/heads/main'",
        )
        assert matches_trigger(trigger, "github", "push", payload) is True

        # No match
        trigger = EventTrigger(
            source="github",
            on="push",
            filter="ref == 'refs/heads/develop'",
        )
        assert matches_trigger(trigger, "github", "push", payload) is False

        # Wildcard match
        payload_feature = self._push_payload(branch="feature/test")
        trigger = EventTrigger(
            source="github",
            on="push",
            filter="glob(ref, 'refs/heads/feature/*')",
        )
        assert matches_trigger(trigger, "github", "push", payload_feature) is True

    def test_branch_filter_pr(self):
        """Branch filter for PR base branch using JMESPath."""
        payload = self._pr_payload(branch="main")

        # Exact match
        trigger = EventTrigger(
            source="github",
            on="pull_request.opened",
            filter="pull_request.base.ref == 'main'",
        )
        assert (
            matches_trigger(trigger, "github", "pull_request.opened", payload) is True
        )

        # No match
        trigger = EventTrigger(
            source="github",
            on="pull_request.opened",
            filter="pull_request.base.ref == 'develop'",
        )
        assert (
            matches_trigger(trigger, "github", "pull_request.opened", payload) is False
        )

    def test_combined_filters(self):
        """Multiple filters using && (AND logic)."""
        payload = self._push_payload(repo="org/test-repo", branch="main")

        # Both match
        filter_expr = (
            "repository.full_name == 'org/test-repo' && ref == 'refs/heads/main'"
        )
        trigger = EventTrigger(source="github", on="push", filter=filter_expr)
        assert matches_trigger(trigger, "github", "push", payload) is True

        # Repository matches, branch doesn't
        filter_expr = (
            "repository.full_name == 'org/test-repo' && ref == 'refs/heads/develop'"
        )
        trigger = EventTrigger(source="github", on="push", filter=filter_expr)
        assert matches_trigger(trigger, "github", "push", payload) is False

    def test_no_filter(self):
        """No filter should match any payload."""
        payload = self._pr_payload()
        trigger = EventTrigger(source="github", on="pull_request.opened")

        assert (
            matches_trigger(trigger, "github", "pull_request.opened", payload) is True
        )


class TestReviewCommentTriggers:
    """An inline comment's key matches its own triggers and no other type's."""

    @pytest.mark.parametrize(
        ("on", "filter_expr", "expected"),
        [
            ("pull_request_review_comment.created", None, True),
            ("pull_request_review_comment.*", None, True),
            (
                "pull_request_review_comment.created",
                "icontains(comment.body, '@openhands') && glob(comment.path, 'src/*')",
                True,
            ),
            (
                "pull_request_review_comment.created",
                "glob(comment.path, 'docs/*')",
                False,
            ),
            ("issue_comment.created", None, False),
            ("pull_request_review.*", None, False),
            ("pull_request.*", None, False),
        ],
    )
    def test_matching(self, on: str, filter_expr: str | None, expected: bool):
        payload = {"comment": {"body": "@openhands fix this", "path": "src/app.py"}}
        trigger = EventTrigger(source="github", on=on, filter=filter_expr)

        assert (
            matches_trigger(
                trigger, "github", "pull_request_review_comment.created", payload
            )
            is expected
        )


class TestIssueCommentFiltering:
    """Tests for issue_comment filtering using JMESPath."""

    def _comment_payload(self, body: str, repo: str = "org/test-repo") -> dict:
        """Create an issue_comment payload dict."""
        return {
            "action": "created",
            "comment": {
                "id": 1,
                "body": body,
                "user": {"id": 1, "login": "testuser"},
            },
            "issue": {
                "number": 10,
                "title": "Test issue",
                "state": "open",
                "labels": [{"name": "bug"}],
                "user": {"id": 1, "login": "testuser"},
            },
            "repository": {
                "id": 123,
                "name": "test-repo",
                "full_name": repo,
                "private": False,
            },
            "sender": {"id": 1, "login": "testuser"},
        }

    def test_body_contains_match(self):
        """Comment containing @openhands-resolver should match."""
        payload = self._comment_payload("Please fix this issue @openhands-resolver")
        trigger = EventTrigger(
            source="github",
            on="issue_comment.created",
            filter="icontains(comment.body, '@openhands-resolver')",
        )

        assert (
            matches_trigger(trigger, "github", "issue_comment.created", payload) is True
        )

    def test_body_contains_no_match(self):
        """Comment without the keyword should not match."""
        payload = self._comment_payload("Regular comment without mention")
        trigger = EventTrigger(
            source="github",
            on="issue_comment.created",
            filter="icontains(comment.body, '@openhands-resolver')",
        )

        assert (
            matches_trigger(trigger, "github", "issue_comment.created", payload)
            is False
        )

    def test_body_contains_case_insensitive(self):
        """icontains should be case-insensitive."""
        payload = self._comment_payload("Please help @OpenHands-Resolver!")
        trigger = EventTrigger(
            source="github",
            on="issue_comment.created",
            filter="icontains(comment.body, '@openhands-resolver')",
        )

        assert (
            matches_trigger(trigger, "github", "issue_comment.created", payload) is True
        )

    def test_body_contains_with_repository_filter(self):
        """Combined body and repository filter."""
        payload = self._comment_payload(
            "@openhands-resolver please fix",
            repo="OpenHands/OpenHands",
        )

        # Both filters match
        trigger = EventTrigger(
            source="github",
            on="issue_comment.created",
            filter=(
                "glob(repository.full_name, 'OpenHands/*') && "
                "icontains(comment.body, '@openhands-resolver')"
            ),
        )
        assert (
            matches_trigger(trigger, "github", "issue_comment.created", payload) is True
        )

        # Body matches, repo doesn't
        trigger = EventTrigger(
            source="github",
            on="issue_comment.created",
            filter=(
                "repository.full_name == 'other/repo' && "
                "icontains(comment.body, '@openhands-resolver')"
            ),
        )
        assert (
            matches_trigger(trigger, "github", "issue_comment.created", payload)
            is False
        )


class TestCustomWebhookEvent:
    """Tests for custom (unknown source) webhook events."""

    def test_parse_custom_webhook_simple(self):
        """Custom webhooks should parse with simple JMESPath expression."""
        payload = {
            "type": "order.created",
            "data": {"order_id": "12345"},
        }

        event = parse_event("custom-source", payload, event_key_expr="type")

        assert event.source == "custom-source"
        assert event.event_key == "order.created"

    def test_parse_custom_webhook_nested(self):
        """Custom webhooks should parse with nested JMESPath expression."""
        payload = {
            "event": {"type": "order.created"},
            "data": {"order_id": "12345"},
        }

        event = parse_event("custom-source", payload, event_key_expr="event.type")

        assert event.source == "custom-source"
        assert event.event_key == "order.created"

    def test_parse_custom_webhook_fallback(self):
        """Custom webhooks should support JMESPath || fallback."""
        payload = {
            "event_name": "payment.completed",
            "data": {"amount": 100},
        }

        # Use || for fallback - try type first, then event_name
        event = parse_event("stripe", payload, event_key_expr="type || event_name")

        assert event.source == "stripe"
        assert event.event_key == "payment.completed"

    def test_custom_webhook_trigger_matching(self):
        """Custom webhook events should match triggers."""
        payload = {
            "event": {"type": "order.created"},
            "data": {"order_id": "12345"},
        }

        trigger = EventTrigger(source="custom-source", on="order.created")
        result = matches_trigger(trigger, "custom-source", "order.created", payload)
        assert result is True

        trigger = EventTrigger(source="custom-source", on="order.*")
        result = matches_trigger(trigger, "custom-source", "order.created", payload)
        assert result is True

        trigger = EventTrigger(source="custom-source", on="user.created")
        result = matches_trigger(trigger, "custom-source", "order.created", payload)
        assert result is False

    def test_custom_webhook_with_filter(self):
        """Custom webhooks should support JMESPath filters."""
        payload = {
            "type": "payment.completed",
            "data": {"amount": 150, "currency": "USD"},
        }

        # Filter on nested data
        trigger = EventTrigger(
            source="stripe",
            on="payment.completed",
            filter="data.amount > `100` && data.currency == 'USD'",
        )
        result = matches_trigger(trigger, "stripe", "payment.completed", payload)
        assert result is True

        # Filter doesn't match
        trigger = EventTrigger(
            source="stripe",
            on="payment.completed",
            filter="data.amount > `200`",
        )
        result = matches_trigger(trigger, "stripe", "payment.completed", payload)
        assert result is False


def _azure_devops_pull_request_payload(event_type: str) -> dict:
    """A trimmed Azure DevOps Service Hook payload for a pull request event."""
    return {
        "id": "2ab4e3d3-b7a6-425e-92b1-5a9982c1269e",
        "eventType": event_type,
        "publisherId": "tfs",
        "resource": {
            "repository": {
                "name": "fabrikam-web",
                "project": {"name": "Fabrikam Fiber"},
            },
            "pullRequestId": 42,
            "status": "active",
            "reviewers": [{"displayName": "Reviewer", "vote": 10}],
        },
        "resourceContainers": {
            "account": {"baseUrl": "https://dev.azure.com/fabrikam/"},
        },
    }


class TestAzureDevOpsEvent:
    """Tests for Azure DevOps Service Hook events."""

    def test_parse_azure_devops_pull_request_created(self):
        """Azure DevOps event keys come from eventType."""
        payload = _azure_devops_pull_request_payload("git.pullrequest.created")

        event = parse_event("azure_devops", payload)

        assert isinstance(event, AzureDevOpsEvent)
        assert event.source == "azure_devops"
        assert event.event_key == "git.pullrequest.created"
        assert event.payload == payload

    def test_parse_azure_devops_pull_request_comment(self):
        """Pull request comments keep the Service Hook's own event type."""
        payload = {
            "eventType": "ms.vss-code.git-pullrequest-comment-event",
            "resource": {
                "comment": {"content": "please review"},
                "pullRequest": {"pullRequestId": 42},
            },
        }

        event = parse_event("azure_devops", payload)

        assert event.event_key == "ms.vss-code.git-pullrequest-comment-event"

    def test_azure_devops_trigger_matching_with_filter(self):
        """Azure DevOps events support wildcards and filters on the raw payload."""
        payload = _azure_devops_pull_request_payload("git.pullrequest.updated")
        trigger = EventTrigger(
            source="azure_devops",
            on="git.pullrequest.*",
            filter=(
                "resource.repository.project.name == 'Fabrikam Fiber' && "
                "length(resource.reviewers[?vote == `10`]) > `0`"
            ),
        )
        other_repo = EventTrigger(
            source="azure_devops",
            on="git.pullrequest.*",
            filter="resource.repository.name == 'other-repo'",
        )

        assert (
            matches_trigger(trigger, "azure_devops", "git.pullrequest.updated", payload)
            is True
        )
        assert (
            matches_trigger(
                other_repo, "azure_devops", "git.pullrequest.updated", payload
            )
            is False
        )

    def test_azure_devops_missing_event_type(self):
        """Azure DevOps events require eventType."""
        with pytest.raises(ValueError, match="Cannot detect azure_devops event type"):
            parse_event("azure_devops", {"resource": {"pullRequestId": 42}})


class TestJiraDcEvent:
    """Tests for Jira Data Center webhook events."""

    def test_parse_jira_dc_comment_created(self):
        """Jira DC event keys come from webhookEvent."""
        payload = {
            "webhookEvent": "comment_created",
            "comment": {"body": "hello"},
            "issue": {"key": "PROJ-123"},
        }

        event = parse_event("jira_dc", payload)

        assert isinstance(event, JiraDcEvent)
        assert event.source == "jira_dc"
        assert event.event_key == "comment_created"
        assert event.payload == payload

    def test_parse_jira_dc_issue_updated(self):
        """Jira DC issue update events are exposed as their webhookEvent."""
        payload = {
            "webhookEvent": "jira:issue_updated",
            "changelog": {"items": []},
            "issue": {"key": "PROJ-123"},
        }

        event = parse_event("jira_dc", payload)

        assert event.source == "jira_dc"
        assert event.event_key == "jira:issue_updated"

    def test_jira_dc_trigger_matching_with_filter(self):
        """Jira DC events support normal trigger filters."""
        payload = {
            "webhookEvent": "comment_created",
            "comment": {"body": "please review @openhands"},
            "issue": {"key": "PROJ-123"},
        }

        trigger = EventTrigger(
            source="jira_dc",
            on="comment_created",
            filter="icontains(comment.body, '@openhands')",
        )

        assert matches_trigger(trigger, "jira_dc", "comment_created", payload) is True

    def test_jira_dc_missing_webhook_event(self):
        """Jira DC events require webhookEvent."""
        with pytest.raises(ValueError, match="Cannot detect jira_dc event type"):
            parse_event("jira_dc", {"issue": {"key": "PROJ-123"}})


class TestBitbucketDataCenterEvent:
    """Tests for Bitbucket Data Center webhook events."""

    def test_parse_bitbucket_data_center_pr_opened(self):
        """Bitbucket Data Center event keys come from eventKey."""
        payload = {
            "eventKey": "pr:opened",
            "pullRequest": {"id": 1, "title": "Test PR"},
            "actor": {"name": "alona"},
        }

        event = parse_event("bitbucket_data_center", payload)

        assert isinstance(event, BitbucketDataCenterEvent)
        assert event.source == "bitbucket_data_center"
        assert event.event_key == "pr:opened"
        assert event.payload == payload

    def test_bitbucket_data_center_trigger_matching_with_filter(self):
        """Bitbucket Data Center events support normal trigger filters."""
        payload = {
            "eventKey": "repo:refs_changed",
            "repository": {
                "slug": "myrepo",
                "project": {"key": "PROJ"},
            },
            "changes": [{"refId": "refs/heads/main"}],
        }

        trigger = EventTrigger(
            source="bitbucket_data_center",
            on="repo:refs_changed",
            filter="repository.project.key == 'PROJ'",
        )

        assert (
            matches_trigger(
                trigger,
                "bitbucket_data_center",
                "repo:refs_changed",
                payload,
            )
            is True
        )

    def test_bitbucket_data_center_missing_event_key(self):
        """Bitbucket Data Center events require eventKey."""
        with pytest.raises(
            ValueError, match="Cannot detect bitbucket_data_center event type"
        ):
            parse_event("bitbucket_data_center", {"repository": {"slug": "repo"}})


class TestMalformedPayloads:
    """Tests for handling malformed payloads."""

    def test_missing_required_fields(self):
        """Missing required fields should raise validation error."""
        # Payload has pull_request key so detection works, but missing required fields
        payload = {
            "action": "opened",
            "pull_request": {},  # Empty - missing required fields
            # Missing repository, sender
        }

        with pytest.raises(Exception):  # Pydantic ValidationError
            parse_event("github", payload)

    def test_empty_payload(self):
        """Empty payload should raise detection error."""
        with pytest.raises(ValueError, match="Cannot detect github event type"):
            parse_event("github", {})

    def test_custom_webhook_missing_event_type(self):
        """Custom webhook with missing event key should raise ValueError."""
        payload = {"data": "test"}

        with pytest.raises(ValueError) as exc_info:
            parse_event("custom-source", payload, event_key_expr="missing.path")

        assert "Could not extract event_key" in str(exc_info.value)
        assert "missing.path" in str(exc_info.value)


class TestEventTypeDetector:
    """Tests for the JMESPath-based EventTypeDetector."""

    def test_simple_key_detection(self):
        """Detect event type from single key presence."""
        # Use contains(keys(@), 'key') for reliable key existence checks
        detector = EventTypeDetector(
            [
                ("release", "contains(keys(@), 'release')"),
                ("push", "contains(keys(@), 'ref')"),
            ]
        )

        assert detector.detect({"release": {}}) == "release"
        assert detector.detect({"ref": "main"}) == "push"

    def test_compound_key_detection(self):
        """Detect event type from multiple key presence (AND)."""
        detector = EventTypeDetector(
            [
                (
                    "issue_comment",
                    "contains(keys(@), 'issue') && contains(keys(@), 'comment')",
                ),
                ("issues", "contains(keys(@), 'issue')"),
            ]
        )

        # Has both keys -> issue_comment
        assert detector.detect({"issue": {}, "comment": {}}) == "issue_comment"
        # Has only issue -> issues
        assert detector.detect({"issue": {}}) == "issues"

    def test_rule_order_specificity(self):
        """More specific rules should come first and win."""
        detector = EventTypeDetector(
            [
                (
                    "pull_request_review",
                    "contains(keys(@), 'pull_request') && contains(keys(@), 'review')",
                ),
                ("pull_request", "contains(keys(@), 'pull_request')"),
            ]
        )

        # Has both -> pull_request_review
        assert (
            detector.detect({"pull_request": {}, "review": {}}) == "pull_request_review"
        )
        # Has only pull_request -> pull_request
        assert detector.detect({"pull_request": {}}) == "pull_request"

    def test_no_match_raises(self):
        """ValueError raised when no rule matches."""
        detector = EventTypeDetector(
            [("push", "contains(keys(@), 'ref') && contains(keys(@), 'commits')")]
        )

        with pytest.raises(ValueError, match="Cannot detect"):
            detector.detect({"unknown_key": 123})

    def test_invalid_expression_raises_at_init(self):
        """Invalid JMESPath expression raises ValueError at init time."""
        with pytest.raises(ValueError, match="Invalid detection rule"):
            EventTypeDetector([("bad", "invalid(((")])

    def test_supported_types(self):
        """supported_types returns list of event types."""
        detector = EventTypeDetector(
            [
                ("type_a", "contains(keys(@), 'a')"),
                ("type_b", "contains(keys(@), 'b')"),
            ]
        )
        assert detector.supported_types == ["type_a", "type_b"]


class TestGitHubAutoDetection:
    """Tests for GitHub event type auto-detection."""

    def _base_payload(self) -> dict:
        """Base payload with required fields."""
        return {
            "repository": {
                "id": 123,
                "name": "test-repo",
                "full_name": "org/test-repo",
                "private": False,
            },
            "sender": {"id": 1, "login": "testuser"},
        }

    def test_detect_pull_request(self):
        """Detect pull_request event."""
        payload = {
            **self._base_payload(),
            "action": "opened",
            "number": 42,
            "pull_request": {
                "number": 42,
                "title": "Test PR",
                "state": "open",
                "head": {"ref": "feature", "sha": "abc"},
                "base": {"ref": "main", "sha": "def"},
                "user": {"id": 1, "login": "testuser"},
            },
        }

        assert detect_github_event_type(payload) == "pull_request"

        event = parse_github_event_auto(payload)
        assert isinstance(event, PullRequestPayload)
        assert event.event_key == "pull_request.opened"

    def test_detect_pull_request_review(self):
        """Detect pull_request_review event (has both pull_request AND review)."""
        payload = {
            **self._base_payload(),
            "action": "submitted",
            "review": {"state": "approved"},
            "pull_request": {
                "number": 42,
                "title": "Test PR",
                "state": "open",
                "head": {"ref": "feature", "sha": "abc"},
                "base": {"ref": "main", "sha": "def"},
                "user": {"id": 1, "login": "testuser"},
            },
        }

        assert detect_github_event_type(payload) == "pull_request_review"

        event = parse_github_event_auto(payload)
        assert isinstance(event, PullRequestReviewPayload)
        assert event.event_key == "pull_request_review.submitted"

    def _review_comment_payload(self, **comment: object) -> dict:
        """An inline comment; GitHub sends its pull request without `merged`."""
        return {
            **self._base_payload(),
            "action": "created",
            "comment": {
                "id": 1,
                "body": "Handle the empty case",
                "path": "src/app.py",
                "line": 12,
                "side": "RIGHT",
                "diff_hunk": "@@ -8,3 +8,5 @@\n+value",
                "user": {"id": 1, "login": "testuser"},
                **comment,
            },
            "pull_request": {
                "number": 42,
                "title": "Test PR",
                "state": "open",
                "head": {"ref": "feature", "sha": "abc"},
                "base": {"ref": "main", "sha": "def"},
                "user": {"id": 1, "login": "testuser"},
            },
        }

    def test_detect_pull_request_review_comment(self):
        """Detect an inline comment (has both pull_request AND comment)."""
        payload = self._review_comment_payload()

        assert detect_github_event_type(payload) == "pull_request_review_comment"

        event = parse_github_event_auto(payload)
        assert isinstance(event, PullRequestReviewCommentPayload)
        assert event.event_key == "pull_request_review_comment.created"
        assert event.comment.body == "Handle the empty case"
        assert event.comment.path == "src/app.py"
        assert event.comment.line == 12

    def test_review_comment_without_a_current_line_still_parses(self):
        """GitHub sends a null `line` for a reply in an outdated thread."""
        event = parse_github_event_auto(
            self._review_comment_payload(line=None, original_line=9, in_reply_to_id=7)
        )

        assert isinstance(event, PullRequestReviewCommentPayload)
        assert event.comment.line is None
        assert event.comment.original_line == 9
        assert event.comment.in_reply_to_id == 7

    def test_review_comment_keeps_the_end_of_a_long_diff_hunk(self):
        """The commented line ends the hunk, so the start is what gets cut."""
        hunk = "+x\n" * MAX_DIFF_HUNK_CHARS + "+commented line"
        event = parse_github_event_auto(self._review_comment_payload(diff_hunk=hunk))

        assert isinstance(event, PullRequestReviewCommentPayload)
        assert event.comment.diff_hunk is not None
        assert len(event.comment.diff_hunk) == MAX_DIFF_HUNK_CHARS
        assert event.comment.diff_hunk.endswith("+commented line")

    def test_detect_issue_comment(self):
        """Detect issue_comment event (has both issue AND comment)."""
        payload = {
            **self._base_payload(),
            "action": "created",
            "issue": {
                "number": 10,
                "title": "Test issue",
                "state": "open",
                "user": {"id": 1, "login": "testuser"},
            },
            "comment": {
                "id": 1,
                "body": "Test comment",
                "user": {"id": 1, "login": "testuser"},
            },
        }

        assert detect_github_event_type(payload) == "issue_comment"

        event = parse_github_event_auto(payload)
        assert isinstance(event, IssueCommentPayload)
        assert event.event_key == "issue_comment.created"

    def test_detect_issues(self):
        """Detect issues event (has issue but NOT comment)."""
        payload = {
            **self._base_payload(),
            "action": "opened",
            "issue": {
                "number": 10,
                "title": "Test issue",
                "state": "open",
                "user": {"id": 1, "login": "testuser"},
            },
        }

        assert detect_github_event_type(payload) == "issues"

        event = parse_github_event_auto(payload)
        assert isinstance(event, IssuesPayload)
        assert event.event_key == "issues.opened"

    def test_detect_push(self):
        """Detect push event (has ref AND commits)."""
        payload = {
            **self._base_payload(),
            "ref": "refs/heads/main",
            "before": "abc123",
            "after": "def456",
            "commits": [],
        }

        assert detect_github_event_type(payload) == "push"

        event = parse_github_event_auto(payload)
        assert isinstance(event, PushPayload)
        assert event.event_key == "push"

    def test_detect_release(self):
        """Detect release event."""
        payload = {
            **self._base_payload(),
            "action": "published",
            "release": {
                "tag_name": "v1.0.0",
                "name": "Release 1.0.0",
            },
        }

        assert detect_github_event_type(payload) == "release"

        event = parse_github_event_auto(payload)
        assert isinstance(event, ReleasePayload)
        assert event.event_key == "release.published"

    def test_detect_workflow_run(self):
        """Detect workflow_run event and keep the fields a CI fix needs."""
        payload = {
            **self._base_payload(),
            "action": "completed",
            "workflow": {"id": 2823525, "name": "CI"},
            "workflow_run": {
                "id": 289782451,
                "name": "CI",
                "path": ".github/workflows/ci.yml",
                "head_branch": "feature",
                "head_sha": "abc123",
                "event": "pull_request",
                "status": "completed",
                "conclusion": "failure",
                "run_number": 163,
                "run_attempt": 2,
                "workflow_id": 2823525,
                "html_url": "https://github.com/org/test-repo/actions/runs/289782451",
                "pull_requests": [
                    {
                        "id": 1,
                        "number": 42,
                        "url": "https://api.github.com/repos/org/test-repo/pulls/42",
                        "head": {
                            "ref": "feature",
                            "sha": "abc123",
                            "repo": {"id": 123},
                        },
                        "base": {"ref": "main", "sha": "def456", "repo": {"id": 123}},
                    }
                ],
            },
        }

        assert detect_github_event_type(payload) == "workflow_run"

        event = parse_github_event_auto(payload)
        assert isinstance(event, WorkflowRunPayload)
        assert event.event_key == "workflow_run.completed"
        assert event.workflow_run.conclusion == "failure"
        assert event.workflow_run.head_branch == "feature"
        assert event.workflow_run.run_attempt == 2
        assert event.workflow_run.pull_requests[0].number == 42
        assert event.workflow_run.pull_requests[0].base.ref == "main"

    def test_detect_check_suite(self):
        """Detect check_suite event and keep the fields a CI gate needs."""
        payload = {
            **self._base_payload(),
            "action": "completed",
            "check_suite": {
                "id": 118578147,
                "head_branch": "feature",
                "head_sha": "abc123",
                "status": "completed",
                "conclusion": "failure",
                "app": {"id": 15368, "slug": "github-actions"},
                "pull_requests": [
                    {
                        "id": 1,
                        "number": 42,
                        "url": "https://api.github.com/repos/org/test-repo/pulls/42",
                        "head": {
                            "ref": "feature",
                            "sha": "abc123",
                            "repo": {"id": 123},
                        },
                        "base": {"ref": "main", "sha": "def456", "repo": {"id": 123}},
                    }
                ],
            },
        }

        event_type = detect_github_event_type(payload)
        event = parse_github_event_auto(payload)

        assert event_type == "check_suite"
        assert isinstance(event, CheckSuitePayload)
        assert event.event_key == "check_suite.completed"
        assert event.check_suite.conclusion == "failure"
        assert event.check_suite.head_sha == "abc123"
        assert event.check_suite.head_branch == "feature"
        assert event.check_suite.pull_requests[0].number == 42

    def test_detect_check_run(self):
        """Detect check_run event, which nests its suite, and keep its result."""
        payload = {
            **self._base_payload(),
            "action": "completed",
            "check_run": {
                "id": 128620228,
                "name": "build",
                "head_sha": "abc123",
                "status": "completed",
                "conclusion": "failure",
                "html_url": "https://github.com/org/test-repo/runs/128620228",
                "check_suite": {"id": 118578147, "head_branch": "feature"},
                "pull_requests": [],
            },
        }

        event_type = detect_github_event_type(payload)
        event = parse_github_event_auto(payload)

        assert event_type == "check_run"
        assert isinstance(event, CheckRunPayload)
        assert event.event_key == "check_run.completed"
        assert event.check_run.name == "build"
        assert event.check_run.conclusion == "failure"
        assert event.check_run.check_suite == CheckRunSuite(head_branch="feature")

    def test_detect_status(self):
        """Detect status event, which has no action, and keep the commit's result."""
        payload = {
            **self._base_payload(),
            "id": 9216538,
            "sha": "abc123",
            "name": "org/test-repo",
            "state": "failure",
            "context": "ci/build",
            "description": "Build failed",
            "target_url": "https://ci.example.com/builds/7",
            "commit": {"sha": "abc123"},
            "branches": [{"name": "feature", "commit": {"sha": "abc123"}}],
        }

        event_type = detect_github_event_type(payload)
        event = parse_github_event_auto(payload)

        assert event_type == "status"
        assert isinstance(event, StatusPayload)
        assert event.event_key == "status"
        assert event.state == "failure"
        assert event.context == "ci/build"
        assert event.sha == "abc123"
        assert event.branches[0].name == "feature"

    def test_detect_unknown_raises(self):
        """Unknown payload structure raises ValueError."""
        payload = {
            **self._base_payload(),
            "unknown_event_type": {"data": "test"},
        }

        with pytest.raises(ValueError, match="Cannot detect github event type"):
            detect_github_event_type(payload)

    def test_parse_event_uses_auto_detection(self):
        """parse_event() uses auto-detection for GitHub payloads."""
        payload = {
            **self._base_payload(),
            "ref": "refs/heads/main",
            "before": "abc",
            "after": "def",
            "commits": [],
        }

        event = parse_event("github", payload)
        assert isinstance(event, PushPayload)
        assert event.event_key == "push"


class TestGitHubDetectionRules:
    """Tests for GITHUB_DETECTION_RULES configuration."""

    def test_rules_are_valid_jmespath(self):
        """All detection rules should be valid JMESPath expressions."""
        # This will raise if any expression is invalid
        detector = EventTypeDetector(GITHUB_DETECTION_RULES, source="github")
        assert len(detector.rules) == len(GITHUB_DETECTION_RULES)

    def test_rules_cover_all_payload_classes(self):
        """Detection rules should cover common event types."""
        detector = EventTypeDetector(GITHUB_DETECTION_RULES, source="github")
        supported = set(detector.supported_types)

        # Core event types should be detectable
        assert "pull_request" in supported
        assert "pull_request_review" in supported
        assert "pull_request_review_comment" in supported
        assert "issues" in supported
        assert "issue_comment" in supported
        assert "push" in supported
        assert "release" in supported
        assert "workflow_run" in supported


class TestHtmlUrlSurvivesParsing:
    """`extra: "ignore"` drops anything not declared.

    A continuation turn links back to what it is answering, and that link is
    only reachable if the parsed model kept `html_url` -- the raw payload is
    not what gets persisted as the run's `event_payload`.
    """

    def test_comment_and_issue_keep_their_links(self):
        payload = {
            "action": "created",
            "comment": {
                "id": 1,
                "body": "Test comment",
                "user": {"id": 1, "login": "testuser"},
                "html_url": "https://github.com/org/test-repo/issues/5#issuecomment-1",
            },
            "issue": {
                "number": 5,
                "title": "Bug report",
                "state": "open",
                "user": {"id": 1, "login": "testuser"},
                "html_url": "https://github.com/org/test-repo/issues/5",
            },
            "repository": {
                "id": 123,
                "name": "test-repo",
                "full_name": "org/test-repo",
                "private": False,
            },
            "sender": {"id": 1, "login": "testuser"},
        }

        event = parse_event("github", payload)

        assert isinstance(event, IssueCommentPayload)
        assert (
            event.comment.html_url
            == "https://github.com/org/test-repo/issues/5#issuecomment-1"
        )
        assert event.issue.html_url == "https://github.com/org/test-repo/issues/5"

    def test_a_payload_without_links_still_parses(self):
        """GitHub always sends it, but the field stays optional."""
        payload = {
            "action": "created",
            "comment": {
                "id": 1,
                "body": "Test comment",
                "user": {"id": 1, "login": "testuser"},
            },
            "issue": {
                "number": 5,
                "title": "Bug report",
                "state": "open",
                "user": {"id": 1, "login": "testuser"},
            },
            "repository": {
                "id": 123,
                "name": "test-repo",
                "full_name": "org/test-repo",
                "private": False,
            },
            "sender": {"id": 1, "login": "testuser"},
        }

        event = parse_event("github", payload)
        assert isinstance(event, IssueCommentPayload)
        assert event.comment.html_url is None
