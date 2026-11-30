"""Memory CRUD: classify_and_remember, declare, forget, update, merge, etc."""

from __future__ import annotations

import logging
import random
import time
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, TypeVar

from carrymem.adapters.base import MemoryEntry, VersioningProvider
from carrymem.constants import BATCH_RECALL_LIMIT, MAX_MESSAGE_LENGTH
from carrymem.core._lifecycle import StorageNotConfiguredError
from carrymem.exceptions import ClassificationError
from carrymem.monitoring import get_metrics_collector
from carrymem.types import (
    ClassificationResult,
    DeclareResult,
    MergeMemoriesResult,
    RollbackMemoryResult,
    UpdateMemoryResult,
)
from carrymem.utils.validators import (
    validate_context,
    validate_language,
    validate_message,
    validate_storage_key,
)

if TYPE_CHECKING:
    from carrymem.adapters.base import StorageAdapter
    from carrymem.engine import MemoryClassificationEngine
    from carrymem.security.permissions import AccessPolicy

logger = logging.getLogger(__name__)

#: Transient SQLite busy/locked failures are retried at the operation level.
#: The driver's busy_timeout covers database-file lock waits, but the WAL
#: wal-index shm lock path (reader racing a checkpoint/reset) returns
#: SQLITE_BUSY *without* consulting the busy handler, so a bounded retry with
#: backoff is the standard remedy. Matched by exception class NAME because the
#: vector path runs on the pysqlite3 driver, whose exception classes are
#: distinct from stdlib sqlite3.
#:
#: Nightly 2026-11-28/29: three attempts ran out inside 0.6s because there was
#: no busy-handler wait to absorb the window. Eight attempts with a capped
#: backoff span about five seconds (0.1+0.2+0.4+0.8+1+1+1). Jitter keeps
#: concurrent processes from retrying in lockstep.
BUSY_RETRY_ATTEMPTS = 8
_BUSY_RETRY_BASE_DELAY_SECONDS = 0.1
_BUSY_RETRY_MAX_DELAY_SECONDS = 1.0

_T = TypeVar("_T")


def _is_transient_busy(exc: BaseException) -> bool:
    """True for transient SQLite busy/locked OperationalErrors."""
    if type(exc).__name__ != "OperationalError":
        return False
    message = str(exc).lower()
    return "locked" in message or "busy" in message


def _reset_busy_connection(adapter: Any) -> None:
    """Roll back any open transaction so a retry starts from a fresh snapshot.

    A failed statement leaves the driver's implicit transaction open with the
    read snapshot taken at failure time; retrying on that connection upgrades
    against the same stale snapshot and fails forever (thread-local lockout).
    ``rollback()`` ends the transaction AND resets all pending statements.
    """
    try:
        conn = adapter.get_raw_connection()
        if conn.in_transaction:
            conn.rollback()
    except Exception:  # NOTE intentional: reset is best-effort before retry
        pass


def _retry_on_busy(operation: Callable[[], _T], *, what: str, reset: Optional[Callable[[], None]] = None) -> _T:
    """Run ``operation``, retrying transient SQLite busy failures with backoff.

    ``reset`` runs between attempts (typically a connection rollback) so each
    retry observes a fresh WAL snapshot instead of the failed attempt's stale
    one.
    """
    attempt = 0
    while True:
        try:
            return operation()
        except Exception as exc:  # NOTE intentional: re-raises everything non-transient
            attempt += 1
            if not _is_transient_busy(exc) or attempt >= BUSY_RETRY_ATTEMPTS:
                raise
            if reset is not None:
                reset()
            delay = min(
                _BUSY_RETRY_BASE_DELAY_SECONDS * (2 ** (attempt - 1)),
                _BUSY_RETRY_MAX_DELAY_SECONDS,
            )
            delay *= random.uniform(0.75, 1.25)
            logger.warning(
                "Transient SQLite busy in %s (attempt %d/%d), retrying in %.1fs: %s",
                what,
                attempt,
                BUSY_RETRY_ATTEMPTS,
                delay,
                exc,
            )
            time.sleep(delay)


class MemoryCRUDMixin:
    """Core CRUD operations for memories: remember, declare, forget, update, history, merge."""

    # Shared instance state provided by LifecycleMixin.__init__.
    _adapter: Optional[StorageAdapter]
    _engine: MemoryClassificationEngine
    _namespace: str

    # ── Cross-Mixin dependencies (TD-037: explicit Protocol contract) ──
    # Declared here for type-checking only; resolved at runtime via Mixin
    # composition in the final CarryMem class.
    if TYPE_CHECKING:
        _access_policy: Optional[AccessPolicy]

        # From ClassificationMixin
        def _validate_and_resolve(
            self,
            message: str,
            context: Optional[Dict[str, Any]],
            force_type: Optional[str],
            session_id: Optional[str],
        ) -> tuple: ...

        def _classify_message(
            self,
            resolved_message: str,
            context: Optional[Dict[str, Any]],
            language: Optional[str],
            force_type: Optional[str],
            message: str,
        ) -> Any: ...

        def _store_entries(
            self,
            classify_result: Dict[str, Any],
            resolved_message: str,
            message: str,
            context: Optional[Dict[str, Any]],
            coreference_resolved: bool,
            force_type: Optional[str],
            session_id: Optional[str],
        ) -> ClassificationResult: ...
        def _count_by_type(self, entries: List[MemoryEntry]) -> Dict[str, int]: ...

        # From BackupMixin
        def _auto_backup(self) -> None: ...

    # ── Permission helpers (P1-8 MVP) ──────────────────────────────

    def _check_write_permission(self, user_id: Optional[str] = None) -> None:
        """Raise SecurityError(CM-403) if user lacks WRITE permission.

        Fail-closed: when an access policy is configured, a user_id MUST be
        provided.  In single-user mode (no policy), all writes are allowed.
        """
        policy = self._access_policy
        if policy is None:
            return  # Single-user mode — no policy configured
        if user_id is None:
            from carrymem.errors import SecurityError

            raise SecurityError(
                code="CM-403",
                message=("WRITE permission required but no user_id provided " "(access policy is configured)."),
                hint=("Provide a user_id via the API or configure the MCP " "handler with a default_user_id."),
            )
        from carrymem.security.permissions import Permission

        policy.require(user_id, Permission.WRITE, resource="memory write")

    def _check_delete_permission(self, user_id: Optional[str] = None) -> None:
        """Raise SecurityError(CM-403) if user lacks DELETE permission.

        Fail-closed: when an access policy is configured, a user_id MUST be
        provided.  In single-user mode (no policy), all deletes are allowed.
        """
        policy = self._access_policy
        if policy is None:
            return  # Single-user mode — no policy configured
        if user_id is None:
            from carrymem.errors import SecurityError

            raise SecurityError(
                code="CM-403",
                message=("DELETE permission required but no user_id provided " "(access policy is configured)."),
                hint=("Provide a user_id via the API or configure the MCP " "handler with a default_user_id."),
            )
        from carrymem.security.permissions import Permission

        policy.require(user_id, Permission.DELETE, resource="memory delete")

    def classify_and_remember(
        self,
        message: str,
        context: Optional[Dict[str, Any]] = None,
        language: Optional[str] = None,
        session_id: Optional[str] = None,
        force_type: Optional[str] = None,
        user_id: Optional[str] = None,
    ) -> ClassificationResult:
        """Classify a message and persist the resulting memory entries.

        Instrumented: the whole call produces exactly one latency sample plus
        either one success counter or one error counter, covering every
        early-return path (redaction, classification failure) as well.
        """
        metrics = get_metrics_collector()
        started = time.perf_counter()
        try:
            result = _retry_on_busy(
                lambda: self._classify_and_remember_impl(message, context, language, session_id, force_type, user_id),
                what="classify_and_remember",
                reset=lambda: _reset_busy_connection(self._adapter),
            )
        except Exception:  # NOTE: intentional — top-level fail-closed wrapper, re-raised after metric
            metrics.increment("classify_and_remember_errors")
            raise
        finally:
            metrics.record_latency("classify_and_remember", (time.perf_counter() - started) * 1000.0)
        metrics.increment("classify_and_remember")
        return result

    def _classify_and_remember_impl(
        self,
        message: str,
        context: Optional[Dict[str, Any]] = None,
        language: Optional[str] = None,
        session_id: Optional[str] = None,
        force_type: Optional[str] = None,
        user_id: Optional[str] = None,
    ) -> ClassificationResult:
        """Uninstrumented implementation of :meth:`classify_and_remember`."""
        self._check_write_permission(user_id)

        # Validate input BEFORE checking storage adapter so that invalid
        # messages (empty / too long) raise ValidationError regardless of
        # whether a storage adapter is configured.
        validate_message(message, max_length=MAX_MESSAGE_LENGTH)

        if not self._adapter:
            raise StorageNotConfiguredError()

        # 1. Validate & resolve (coreference + redaction check)
        # _validate_and_resolve is provided by ClassificationMixin at runtime
        validator = self._validate_and_resolve
        resolved_message, should_continue, redact_result, coreference_resolved = validator(
            message, context, force_type, session_id
        )
        if not should_continue:
            return {
                "stored": False,
                "should_remember": False,
                "entries": [],
                "storage_keys": [],
                "type": "auto_redacted",
                "content": str(message)[:100] if message else "",
                "error": redact_result or "Blocked by redaction",  # type: ignore[typeddict-unknown-key]
                "summary": {  # type: ignore[typeddict-item]
                    "redacted": True,
                    "redact_reason": redact_result or "Sensitive content detected",
                },
            }

        # 2. Classify
        try:
            classify_result = self._classify_message(resolved_message, context, language, force_type, message)
        except ClassificationError as e:
            logger.warning("Classification failed: %s", e)
            return {
                "stored": False,
                "should_remember": False,
                "entries": [],
                "storage_keys": [],
                "type": "unknown",
                "content": message,
                "error": str(e),  # type: ignore[typeddict-unknown-key]
            }
        if isinstance(classify_result, list) and len(classify_result) == 0:
            base_result = self.classify_message(resolved_message, context=context, language=language)
            return {
                **base_result,
                "stored": False,
                "storage_keys": [],
            }

        # 3. Store & post-process (with audit logging)
        try:
            result = self._store_entries(
                classify_result,
                resolved_message,
                message,
                context,
                coreference_resolved,
                force_type,
                session_id,
            )
            if self._adapter:
                self._adapter.log_audit(
                    "remember",
                    storage_key=next(iter(result.get("storage_keys") or []), None),
                    memory_type=classify_result.get("memory_type") if isinstance(classify_result, dict) else None,
                    success=True,
                    details={"message_preview": message[:100]},
                )
            return result
        except Exception as exc:  # NOTE: intentional — audit must log *any* persistence failure
            if self._adapter:
                self._adapter.log_audit(
                    "remember",
                    success=False,
                    details={"error": str(exc), "message_preview": message[:100]},
                )
            raise

    def store_messages(
        self,
        messages: List[str],
        force_type: Optional[str] = None,
        session_id: Optional[str] = None,
        user_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Persist multiple messages in a single transaction.

        When force_type is provided, skips per-message classification and
        stores all messages with the given type. This is 20-50x faster than
        calling classify_and_remember in a loop because it avoids repeated
        LLM/embedding inference.

        Args:
            messages: List of message strings to store.
            force_type: Memory type to assign to all messages. When provided,
                classification is skipped. When None, falls back to
                classify_and_remember per message (slow path).
            session_id: Optional session ID to attach to all entries.
            user_id: Optional user ID for permission check.

        Returns:
            Dict with 'stored_count', 'storage_keys', 'errors', and 'elapsed_ms'.
        """
        self._check_write_permission(user_id)

        if not self._adapter:
            raise StorageNotConfiguredError()

        if not messages:
            return {
                "stored_count": 0,
                "storage_keys": [],
                "errors": [],
                "elapsed_ms": 0.0,
            }

        import time as _time

        from carrymem.constants import DEFAULT_FORCE_TYPE_CONFIDENCE

        start = _time.perf_counter()
        errors: List[str] = []
        storage_keys: List[str] = []

        if force_type:
            # Fast path: skip classification, build entries directly.
            entries: List[MemoryEntry] = []
            for msg in messages:
                try:
                    validate_message(msg, max_length=MAX_MESSAGE_LENGTH)
                    entry = MemoryEntry(
                        content=msg,
                        raw_text=msg,
                        type=force_type,
                        confidence=DEFAULT_FORCE_TYPE_CONFIDENCE,
                        suggested_action="store",
                    )
                    if session_id:
                        entry.metadata = {"session_id": session_id}
                    entries.append(entry)
                except (ValueError, TypeError) as e:
                    errors.append(f"Validation failed for message: {e}")

            if entries:
                try:
                    stored = self._adapter.store_batch(entries)
                    for s in stored:
                        storage_keys.append(s.storage_key)
                except (ValueError, KeyError, TypeError, RuntimeError) as e:
                    errors.append(f"Batch insert failed: {e}")
        else:
            # Slow path: classify each message individually.
            for msg in messages:
                try:
                    result = self.classify_and_remember(msg, session_id=session_id, user_id=user_id)
                    storage_keys.extend(result.get("storage_keys", []))
                except (ValueError, KeyError, TypeError, RuntimeError) as e:
                    errors.append(str(e))

        elapsed_ms = (_time.perf_counter() - start) * 1000
        return {
            "stored_count": len(storage_keys),
            "storage_keys": storage_keys,
            "errors": errors,
            "elapsed_ms": elapsed_ms,
        }

    def classify_message(
        self,
        message: str,
        context: Optional[Dict[str, Any]] = None,
        language: Optional[str] = None,
    ) -> ClassificationResult:
        """Classify a message into memory entries without persisting."""
        validate_message(message, max_length=MAX_MESSAGE_LENGTH)
        validate_context(context)
        validate_language(language)
        result = self._engine.process_message(message, context=context, language=language)

        matches = result.get("matches", [])
        entries = []
        for m in matches:
            entry = MemoryEntry(
                id=m.get("id", ""),
                type=m.get("memory_type") or m.get("type", "unknown"),
                content=m.get("content", ""),
                raw_text=message,
                confidence=m.get("confidence", 0.0),
                tier=m.get("tier", 2),
                source_layer=m.get("source_layer", "unknown"),
                reasoning=m.get("reasoning", ""),
                suggested_action=m.get("suggested_action", "store"),
                recall_hint=m.get("recall_hint"),
                metadata=m.get("metadata", {}),
            )
            entry.memory_nature = entry.infer_memory_nature()
            entries.append(entry)

        return {
            "should_remember": len(entries) > 0,
            "entries": [e.to_dict() for e in entries],  # type: ignore[misc]
            "summary": {
                "total_entries": len(entries),
                "by_type": self._count_by_type(entries),
            },
        }

    def declare(
        self,
        message: str,
        context: Optional[Dict[str, Any]] = None,
        user_id: Optional[str] = None,
    ) -> DeclareResult:
        """Explicitly declare and store a message as a memory."""
        self._check_write_permission(user_id)

        validate_message(message)
        validate_context(context)
        if not self._adapter:
            raise StorageNotConfiguredError()

        result = self._engine.process_message(message, context=context)
        matches = result.get("matches", [])

        if not matches:
            entry = MemoryEntry(
                id="",
                type="user_preference",
                content=message,
                confidence=1.0,
                tier=2,
                source_layer="declaration",
                reasoning="User explicit declaration",
                suggested_action="store",
                metadata={"original_message": message, "source": "declaration"},
            )
            matches = [entry]
        else:
            entries = []
            for m in matches:
                entry = MemoryEntry(
                    id=m.get("id", ""),
                    type=m.get("memory_type") or m.get("type", "unknown"),
                    content=m.get("content", ""),
                    confidence=1.0,
                    tier=m.get("tier", 2),
                    source_layer="declaration",
                    reasoning=(m.get("reasoning") or "") + " (explicit declaration)",
                    suggested_action="store",
                    recall_hint=m.get("recall_hint"),
                    metadata={**m.get("metadata", {}), "source": "declaration"},
                )
                entries.append(entry)
            matches = entries

        stored_memories = []
        storage_keys = []
        for entry in matches:
            stored = self._adapter.store_entry(entry)
            stored_memories.append(stored.to_dict())
            storage_keys.append(stored.storage_key)

        self._auto_backup()

        if self._adapter:
            self._adapter.log_audit(
                "declare",
                storage_key=storage_keys[0] if storage_keys else None,
                success=True,
                details={"storage_keys": storage_keys},
            )

        return {
            "declared": True,
            "entries": stored_memories,  # type: ignore[typeddict-item]
            "storage_keys": storage_keys,
            "source": "declaration",
            "summary": {
                "total_entries": len(stored_memories),
                "by_type": self._count_by_type(matches),
            },
        }

    def declare_preference(
        self,
        message: str,
        context: Optional[Dict[str, Any]] = None,
        user_id: Optional[str] = None,
    ) -> DeclareResult:
        """Alias for :meth:`declare` storing a user preference."""
        return self.declare(message, context, user_id=user_id)

    def pause_memory(
        self,
        storage_key: str,
        reason: Optional[str] = None,
        user_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Pause a memory without changing content or version history."""
        self._check_write_permission(user_id)
        if not self._adapter:
            raise StorageNotConfiguredError()
        validate_storage_key(storage_key)
        method = getattr(self._adapter, "pause_memory", None)
        if not callable(method):
            raise ValueError("Memory pause is not supported by this adapter")
        result = method(storage_key, reason)
        self._auto_backup()
        if result is None:
            return {"paused": False, "storage_key": storage_key, "error": f"Memory not found: {storage_key}"}
        return {"paused": True, **result.to_dict()}

    def resume_memory(self, storage_key: str, user_id: Optional[str] = None) -> Dict[str, Any]:
        """Resume a memory without changing content or version history."""
        self._check_write_permission(user_id)
        if not self._adapter:
            raise StorageNotConfiguredError()
        validate_storage_key(storage_key)
        method = getattr(self._adapter, "resume_memory", None)
        if not callable(method):
            raise ValueError("Memory resume is not supported by this adapter")
        result = method(storage_key)
        self._auto_backup()
        if result is None:
            return {"resumed": False, "storage_key": storage_key, "error": f"Memory not found: {storage_key}"}
        return {"resumed": True, **result.to_dict()}

    def forget_memory(self, memory_id: str, user_id: Optional[str] = None) -> bool:
        """Delete a memory by its storage key."""
        self._check_delete_permission(user_id)

        if not self._adapter:
            raise StorageNotConfiguredError()

        validate_storage_key(memory_id)
        result = self._adapter.delete(memory_id)
        self._auto_backup()

        if self._adapter:
            self._adapter.log_audit(
                "forget",
                storage_key=memory_id,
                success=result,
            )
        return result

    def update_memory(
        self,
        storage_key: str,
        new_content: str,
        reason: Optional[str] = None,
        user_id: Optional[str] = None,
    ) -> UpdateMemoryResult:
        """Update a memory's content, creating a new version."""
        self._check_write_permission(user_id)

        if not self._adapter:
            raise StorageNotConfiguredError()

        if not self._adapter.capabilities.get("versioning", False):
            raise ValueError("Memory versioning not supported by this adapter")

        if not isinstance(self._adapter, VersioningProvider):
            raise ValueError("Memory versioning not supported by this adapter")

        result = self._adapter.update_memory(storage_key, new_content, reason)
        if result is None:
            if self._adapter:
                self._adapter.log_audit(
                    "update",
                    storage_key=storage_key,
                    success=False,
                    details={"error": "not found"},
                )
            return {"updated": False, "error": f"Memory not found: {storage_key}"}

        self._adapter.invalidate_cache()

        self._auto_backup()

        if self._adapter:
            self._adapter.log_audit(
                "update",
                storage_key=storage_key,
                success=True,
                details={"version": result.version},
            )

        return {
            "updated": True,
            "storage_key": result.storage_key,
            "version": result.version,
            "content": result.content,
        }

    def get_memory_history(
        self,
        storage_key: str,
    ) -> List[Dict[str, Any]]:
        """Return the version history for a memory."""
        if not self._adapter:
            raise StorageNotConfiguredError()

        if not self._adapter.capabilities.get("versioning", False):
            raise ValueError("Memory versioning not supported by this adapter")

        return self._adapter.get_memory_history(storage_key)  # type: ignore[attr-defined, no-any-return]

    def rollback_memory(
        self,
        storage_key: str,
        version: int,
    ) -> RollbackMemoryResult:
        """Roll a memory back to a previous version."""
        if not self._adapter:
            raise StorageNotConfiguredError()

        if not self._adapter.capabilities.get("versioning", False):
            raise ValueError("Memory versioning not supported by this adapter")

        if not isinstance(self._adapter, VersioningProvider):
            raise ValueError("Memory versioning not supported by this adapter")

        result = self._adapter.rollback_memory(storage_key, version)
        if result is None:
            return {"rolled_back": False, "error": "Memory or version not found"}

        self._adapter.invalidate_cache()

        self._auto_backup()

        return {
            "rolled_back": True,
            "storage_key": result.storage_key,
            "version": result.version,
            "content": result.content,
        }

    def merge_memories(
        self,
        namespaces: Optional[List[str]] = None,
        strategy: str = "latest_wins",
        conflict_callback: Optional[Callable[[List[Dict[str, Any]]], None]] = None,
    ) -> MergeMemoriesResult:
        """Merge memories across namespaces, removing duplicates."""
        from carrymem.merge import merge_memories as _merge

        if not self._adapter:
            raise StorageNotConfiguredError()

        if not self._adapter.capabilities.get("versioning", False):
            return {"error": "Merge not supported by this adapter"}

        ns_list = namespaces or [self._namespace]
        all_memories = []
        for ns in ns_list:
            results = self._adapter.recall("", limit=BATCH_RECALL_LIMIT, namespaces=[ns])
            all_memories.extend([r.to_dict() for r in results])

        conflicts_before = len(all_memories)
        merged = _merge(
            memories=all_memories,
            strategy=strategy,
            conflict_callback=conflict_callback,
        )
        duplicates_removed = conflicts_before - len(merged)

        return {
            "total_input": conflicts_before,
            "total_output": len(merged),
            "duplicates_removed": duplicates_removed,
            "strategy": strategy,
            "namespaces": ns_list,
            "memories": merged,
        }
