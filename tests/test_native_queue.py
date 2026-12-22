"""Offline contract tests for the desktop owner's native message queue."""
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
import sys
import unittest
from unittest.mock import Mock, patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import doorbell_appserver as app


class NativeQueueTests(unittest.TestCase):
    def setUp(self):
        self.now = 0.0
        self.thread = {"id": "desktop-thread", "model": app.MODEL,
                       "reasoningEffort": "low"}
        self.submission_id = "task-001.json"
        self.prompt = "只處理這一筆任務，回覆你好"
        self.record = {"thread_id": self.thread["id"]}
        self.snapshots = []
        self.trace = []
        self.enqueued = False
        self.add_error = None
        self.delete_result = True
        self.consume_at = 1.0
        self.complete_at = 2.0
        self.terminal_status = "completed"
        self.client_id = None
        self.client = Mock(spec=["request", "deadline", "cancel_check"])
        self.client.deadline = 5.0
        self.client.cancel_check = None
        self.client.request.side_effect = self.request
        self.emit = Mock()
        self.persist = Mock(side_effect=self.save)
        self.clock = SimpleNamespace(monotonic=lambda: self.now,
                                     sleep=Mock(side_effect=self.sleep))
        self.addCleanup(patch.stopall)
        patch.object(app, "time", self.clock).start()
        # A test must never start an app-server or reach a real model.
        patch.object(app, "Client", side_effect=AssertionError("real Client forbidden")).start()

    def save(self):
        self.snapshots.append(deepcopy(self.record))
        self.trace.append(("persist", deepcopy(self.record)))

    def sleep(self, seconds):
        self.assertGreater(seconds, 0)
        self.assertLessEqual(seconds, 1)
        self.now += seconds
        self.assertLessEqual(self.now, 20, "unbounded polling")

    def queued_item(self):
        return {"id": "native-queue-001", "clientUserMessageId": self.client_id}

    def task_turn(self, status=None, text="你好"):
        status = status or self.terminal_status
        return {"id": "our-turn", "status": status,
                "completedAt": 1730000007 if status in {"completed", "failed", "interrupted"} else None,
                "items": [{"id": "our-user", "type": "userMessage",
                           "clientId": self.client_id,
                           "content": [{"type": "text", "text": self.prompt}]},
                          {"id": "our-agent", "type": "agentMessage", "text": text}]}

    def turns(self):
        if not self.enqueued or self.now < self.consume_at:
            return []
        return [self.task_turn("inProgress" if self.now < self.complete_at
                               else self.terminal_status,
                               "你" if self.now < self.complete_at else "你好")]

    def request(self, method, params):
        self.assertLess(len(self.client.request.call_args_list), 150, "unbounded RPC loop")
        self.trace.append((method, deepcopy(params)))
        self.assertEqual(params["threadId"], self.thread["id"])
        if method == "thread/queue/list":
            data = [self.queued_item()] if self.enqueued and self.now < self.consume_at else []
            return {"data": data, "nextCursor": None}
        if method == "thread/turns/list":
            self.assertEqual(params["itemsView"], "full")
            return {"data": self.turns(), "nextCursor": None}
        if method == "thread/queue/add":
            self.assertTrue(self.snapshots, "intent must be durable before queue/add")
            durable = self.snapshots[-1]["native_submission"]
            self.assertEqual(durable, self.record["native_submission"])
            self.assertEqual(durable["state"], "intent")
            self.assertEqual(durable["thread_id"], self.thread["id"])
            self.assertEqual(durable["submission_id"], self.submission_id)
            self.assertEqual(params["clientUserMessageId"], durable["client_id"])
            self.assertEqual(params["input"], [{"type": "text", "text": self.prompt}])
            self.client_id = params["clientUserMessageId"]
            if self.add_error:
                raise self.add_error
            self.enqueued = True
            return {"queuedSubmission": self.queued_item()}
        if method == "thread/queue/delete":
            self.assertEqual(params["queuedSubmissionId"], "native-queue-001")
            if self.delete_result:
                self.enqueued = False
            else:
                # The desktop won the delete/dequeue race.
                self.consume_at = self.now
            return {"deleted": self.delete_result}
        self.fail(f"unexpected RPC (no resume, start, or interrupt allowed): {method}")

    def run_dispatch(self, **kwargs):
        return app.native_queue_dispatch(
            self.client, self.thread, self.prompt, self.record, self.persist,
            "low", self.submission_id, emit=self.emit, **kwargs)

    def calls(self, method):
        return [call for call in self.client.request.call_args_list if call.args[0] == method]

    def prepare_stall(self, *, writer_is_busy=False):
        self.consume_at = 100
        previous = {"id": "previous", "status": "interrupted",
                    "completedAt": 1730000001, "items": []}
        original = self.request
        direct = False

        def request(method, params):
            nonlocal direct
            if method == "thread/resume":
                self.assertEqual(params, {"threadId": self.thread["id"]})
                self.assertEqual(self.snapshots[-1]["native_submission"]["state"], "takeover_ready")
                self.assertFalse(self.enqueued)
                if writer_is_busy:
                    raise app.RPCError(method, {"code": -32600,
                                               "message": "thread already has an active writer"})
                return {}
            if method == "turn/start":
                self.assertEqual(self.snapshots[-1]["native_submission"]["state"], "takeover_starting")
                self.assertEqual(params["clientUserMessageId"], self.client_id)
                self.assertEqual(params["input"], [{"type": "text", "text": self.prompt}])
                self.assertEqual(params["threadId"], self.thread["id"])
                self.assertFalse(self.enqueued)
                direct = True
                return {"turn": self.task_turn()}
            if method == "thread/turns/list" and direct:
                return {"data": [self.task_turn(), previous], "nextCursor": None}
            result = original(method, params)
            if method == "thread/turns/list":
                result["data"].append(previous)
            return result

        self.client.request.side_effect = request

    def test_stalled_queue_after_interrupt_takes_over_in_same_thread(self):
        self.prepare_stall()
        self.assertEqual(self.run_dispatch(takeover_seconds=2)["status"], "done")
        methods = [call.args[0] for call in self.client.request.call_args_list]
        self.assertEqual(methods.count("turn/start"), 1)
        self.assertLess(methods.index("thread/queue/delete"), methods.index("thread/resume"))
        self.assertLess(methods.index("thread/resume"), methods.index("turn/start"))

    def test_takeover_does_not_send_when_delete_loses_race(self):
        self.prepare_stall()
        self.delete_result = False
        self.assertEqual(self.run_dispatch(takeover_seconds=2)["status"], "done")
        self.assertEqual(len(self.calls("thread/queue/delete")), 1)
        self.assertFalse(self.calls("thread/resume"))
        self.assertFalse(self.calls("turn/start"))

    def test_takeover_does_not_delete_when_client_turn_exists(self):
        self.prepare_stall()
        self.consume_at = 2
        self.assertEqual(self.run_dispatch(takeover_seconds=2)["status"], "done")
        self.assertFalse(self.calls("thread/queue/delete"))
        self.assertFalse(self.calls("turn/start"))

    def test_takeover_busy_writer_leaves_safe_retry_checkpoint(self):
        self.prepare_stall(writer_is_busy=True)
        with self.assertRaises(app.RPCError) as error:
            self.run_dispatch(takeover_seconds=2)
        self.assertTrue(app.writer_busy(error.exception))
        self.assertEqual(self.record["native_submission"]["state"], "takeover_ready")
        self.assertFalse(self.calls("turn/start"))
        self.prepare_stall()
        self.assertEqual(self.run_dispatch(takeover_seconds=2)["status"], "done")
        self.assertEqual(len(self.calls("thread/queue/add")), 1)
        self.assertEqual(len(self.calls("thread/queue/delete")), 1)

    def restore_receipt(self, state="queued", **changes):
        self.client_id = str(uuid.uuid5(uuid.NAMESPACE_URL, "muse-bridge:" + self.submission_id))
        self.record["native_submission"] = {
            "submission_id": self.submission_id, "thread_id": self.thread["id"],
            "client_id": self.client_id, "state": state,
            "queued_submission_id": "native-queue-001", **changes}

    def test_mismatch_after_submission_does_not_claim_not_dispatched(self):
        self.restore_receipt("running", turn_id="active-turn")
        self.thread["reasoningEffort"] = "high"
        result = self.run_dispatch()
        self.assertEqual(result["status"], "attention")
        self.assertTrue(result["effects_unknown"])
        self.assertNotIn("本筆未派入", result["report"])
        self.assertIn("曾有原生提交紀錄", result["report"])
        self.client.request.assert_not_called()
        self.record["native_submission"]["state"] = "completed"
        self.assertEqual(self.run_dispatch()["status"], "attention")

    def test_mismatch_message_explains_requested_current_and_owner_action(self):
        self.thread["reasoningEffort"] = "high"
        result = self.run_dispatch()
        self.assertIn(app.MODEL + " / low", result["report"])
        self.assertIn(app.MODEL + " / high", result["report"])
        self.assertIn("請主人把桌面切到", result["report"])

    def test_model_and_effort_mismatches_block_without_queue_or_config_changes(self):
        for changes in ({"model": "different-model"}, {"reasoningEffort": "high"},
                        {"model": None}, {"reasoningEffort": None}):
            with self.subTest(changes=changes):
                original = deepcopy(self.record)
                self.thread.update(model=app.MODEL, reasoningEffort="low")
                self.thread.update(changes)
                result = self.run_dispatch()
                self.assertEqual(result["status"], "blocked")
                self.assertEqual(result["reason"], "native_settings_mismatch")
                self.assertFalse(result["effects_unknown"])
                self.assertEqual(self.record, original)
        self.client.request.assert_not_called()
        self.persist.assert_not_called()

    def test_intent_is_durable_before_add_and_completion_uses_original_thread(self):
        result = self.run_dispatch()
        self.assertEqual(result["status"], "done")
        self.assertEqual(result["turn_status"], "completed")
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(result["thread_id"], "desktop-thread")
        self.assertEqual(result["turn_id"], "our-turn")
        self.assertEqual(result["report"], "你好")
        self.assertEqual(result["native_submission_id"], "native-queue-001")
        self.assertEqual(self.snapshots[0]["native_submission"]["state"], "intent")
        self.assertEqual(self.snapshots[-1]["native_submission"]["state"], "completed")
        self.assertEqual(self.record["turn_id"], "our-turn")
        self.assertEqual(len(self.calls("thread/queue/add")), 1)
        methods = {call.args[0] for call in self.client.request.call_args_list}
        self.assertTrue(methods <= {"thread/queue/add", "thread/queue/list", "thread/turns/list"})

    def test_client_message_id_is_stable_uuid5_from_submission_id(self):
        self.run_dispatch()
        expected = str(uuid.uuid5(uuid.NAMESPACE_URL, "muse-bridge:" + self.submission_id))
        self.assertEqual(self.client_id, expected)
        self.assertEqual(uuid.UUID(self.client_id).version, 5)
        self.record = {"thread_id": self.thread["id"]}
        self.run_dispatch()
        self.assertEqual(self.record["native_submission"]["client_id"], expected)
        # The durable queue/turn already exists: identity reconciliation, not replay.
        self.assertEqual(len(self.calls("thread/queue/add")), 1)

    def test_polling_sleeps_one_second_and_emits_incremental_progress(self):
        self.run_dispatch()
        self.assertEqual([call.args[0] for call in self.clock.sleep.call_args_list], [1, 1])
        kinds = [call.args[0] for call in self.emit.call_args_list]
        for kind in ("thread/native_queued", "turn/started", "item/started",
                     "item/agentMessage/delta", "item/completed", "turn/completed"):
            self.assertIn(kind, kinds)
        deltas = [call.args[1]["delta"] for call in self.emit.call_args_list
                  if call.args[0] == "item/agentMessage/delta"]
        self.assertEqual(deltas, ["你", "好"])
        self.assertEqual(kinds.count("turn/started"), 1)
        for call in self.emit.call_args_list:
            self.assertEqual(call.args[1]["threadId"], "desktop-thread")

    def assert_compaction_completion(self, fields, expected, status="completed"):
        import tempfile
        import doorbell_context as context

        self.terminal_status = status
        original = self.task_turn

        def task_turn(*args, **kwargs):
            turn = original(*args, **kwargs)
            turn["items"].append({"id": "compact-1", "type": "contextCompaction", **fields})
            return turn

        with patch.object(self, "task_turn", side_effect=task_turn):
            result = self.run_dispatch()
        self.assertEqual(result["turn_status"], status)
        completions = [call.args[1] for call in self.emit.call_args_list
                       if call.args[0] == "item/completed"]
        self.assertEqual(sum(item["id"] == "compact-1" for item in completions), expected)
        # Mirror the scheduler's completion/type gate against the real counter,
        # using only a disposable directory and never sending notifications.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for item in completions:
                if item.get("type") == "contextCompaction" and item.get("id"):
                    context.observe(root, item["threadId"], item["id"])
            view = context.snapshot(root, self.thread["id"])
            self.assertEqual((view["count"], view["observed"]), (expected, expected))
        # Ordinary items without timestamps retain terminal completion fallback.
        self.assertEqual(sum(item["id"] == "our-agent" for item in completions), 1)
        self.assertEqual(sum(item["id"] == "our-user" for item in completions), 1)

    def test_terminal_turn_does_not_complete_compaction_without_timestamp(self):
        self.assert_compaction_completion({}, 0)

    def test_failed_turn_does_not_complete_compaction_without_timestamp(self):
        self.assert_compaction_completion({}, 0, status="failed")

    def test_interrupted_turn_does_not_complete_compaction_without_timestamp(self):
        self.assert_compaction_completion({}, 0, status="interrupted")

    def test_terminal_turn_does_not_complete_compaction_with_null_timestamp(self):
        self.assert_compaction_completion({"completedAtMs": None}, 0)

    def test_compaction_with_completion_timestamp_is_counted_once_across_polls(self):
        self.assert_compaction_completion({"completedAtMs": 1730000007000}, 1)

    def test_compaction_with_zero_completion_timestamp_is_counted_once(self):
        self.assert_compaction_completion({"completedAtMs": 0}, 1)

    def test_existing_queue_is_reconciled_by_client_id_across_pages(self):
        self.restore_receipt()
        self.enqueued = True
        original = self.request

        def paginated(method, params):
            if method == "thread/queue/list" and not params.get("cursor"):
                return {"data": [{"id": "someone-elses-queue", "clientUserMessageId": "other"}],
                        "nextCursor": "queue-page-2"}
            return original(method, params)

        self.client.request.side_effect = paginated
        result = self.run_dispatch()
        self.assertEqual(result["status"], "done")
        self.assertFalse(self.calls("thread/queue/add"))
        self.assertTrue(any(call.args[1].get("cursor") == "queue-page-2"
                            for call in self.calls("thread/queue/list")))

    def test_consumed_turn_is_found_by_user_client_id_across_full_item_pages(self):
        self.restore_receipt(state="attention")
        original = self.request
        unrelated = {"id": "foreign-turn", "status": "completed", "completedAt": 1730000000,
                     "items": [{"id": "foreign-user", "type": "userMessage", "clientId": "other"},
                               {"id": "foreign-agent", "type": "agentMessage", "text": "wrong"}]}

        def paginated(method, params):
            if method == "thread/turns/list":
                self.assertEqual(params["itemsView"], "full")
                if not params.get("cursor"):
                    return {"data": [unrelated], "nextCursor": "turn-page-2"}
                self.assertEqual(params["cursor"], "turn-page-2")
                return {"data": [self.task_turn()], "nextCursor": None}
            return original(method, params)

        self.client.request.side_effect = paginated
        result = self.run_dispatch()
        self.assertEqual(result["turn_id"], "our-turn")
        self.assertEqual(result["report"], "你好")
        self.assertFalse(self.calls("thread/queue/add"))

    def test_cancel_before_add_has_no_model_visible_effect(self):
        self.client.cancel_check = Mock(return_value=True)
        result = self.run_dispatch()
        self.assertEqual(result["status"], "cancelled")
        self.assertFalse(result["effects_unknown"])
        self.assertEqual(self.record["native_submission"]["state"], "cancelled")
        self.assertFalse(self.calls("thread/queue/add"))
        self.assertFalse(self.calls("thread/queue/delete"))

    def test_cancel_deletes_only_our_unstarted_queued_message(self):
        controls = Mock(return_value=[{"id": "cancel-1", "action": "cancel"}])
        result = self.run_dispatch(controls=controls)
        self.assertEqual(result["status"], "cancelled")
        self.assertFalse(result["effects_unknown"])
        self.assertEqual(len(self.calls("thread/queue/delete")), 1)
        self.assertEqual(self.record["native_submission"]["state"], "cancelled")
        self.clock.sleep.assert_not_called()

    def test_delete_false_follows_real_turn_and_never_claims_cancelled(self):
        self.delete_result = False
        controls = Mock(return_value=[{"id": "cancel-1", "action": "cancel"}])
        result = self.run_dispatch(controls=controls)
        self.assertEqual(result["status"], "done")
        self.assertEqual(result["turn_status"], "completed")
        self.assertEqual(result["turn_id"], "our-turn")
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(len(self.calls("thread/queue/delete")), 1)
        controls.assert_called_once()
        self.assertIn("control/failed", [call.args[0] for call in self.emit.call_args_list])

    def test_timeout_can_safely_withdraw_unstarted_queue_entry(self):
        self.consume_at = float("inf")
        self.client.deadline = 2.0
        result = self.run_dispatch()
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["reason"], "native_queue_timeout")
        self.assertFalse(result["effects_unknown"])
        self.assertNotEqual(result["exit_code"], 0)
        self.assertEqual(self.record["native_submission"]["state"], "withdrawn")
        self.assertEqual(len(self.calls("thread/queue/delete")), 1)
        self.assertGreater(self.client.deadline, self.now, "cleanup RPCs need bounded extra time")

    def test_consumed_without_turn_is_attention_and_not_reenqueued(self):
        self.consume_at = 0.0
        self.client.deadline = 2.0
        self.turns = lambda: []
        result = self.run_dispatch()
        self.assertEqual(result["status"], "attention")
        self.assertEqual(result["reason"], "native_outcome_unknown")
        self.assertTrue(result["effects_unknown"])
        self.assertEqual(len(self.calls("thread/queue/add")), 1)
        self.assertFalse(self.calls("thread/queue/delete"))
        self.assertEqual(self.record["native_submission"]["state"], "attention")
        result = self.run_dispatch()
        self.assertEqual(result["status"], "attention")
        self.assertEqual(len(self.calls("thread/queue/add")), 1)

    def test_unknown_add_failure_persists_intent_and_same_task_never_readds(self):
        for error in (TimeoutError("lost add response"), OSError("connection lost")):
            with self.subTest(error=type(error).__name__):
                self.record = {"thread_id": self.thread["id"]}
                self.snapshots.clear()
                self.client.request.reset_mock()
                self.add_error = error
                with self.assertRaises(type(error)):
                    self.run_dispatch()
                self.assertEqual(self.snapshots[0]["native_submission"]["state"], "intent")
                self.assertEqual(self.snapshots[-1]["native_submission"]["state"], "attention")
                # Simulate a restart using only the last durable receipt.
                self.record = deepcopy(self.snapshots[-1])
                self.add_error = None
                result = self.run_dispatch()
                self.assertEqual(result["status"], "attention")
                self.assertTrue(result["effects_unknown"])
                self.assertEqual(len(self.calls("thread/queue/add")), 1)

    def test_persist_failure_stops_before_any_enqueue(self):
        self.persist.side_effect = OSError("durable storage unavailable")
        with self.assertRaises(OSError):
            self.run_dispatch()
        self.client.request.assert_not_called()

    def test_nonterminal_previous_task_blocks_new_submission(self):
        self.restore_receipt(submission_id="previous-task.json", state="attention")
        result = self.run_dispatch()
        self.assertEqual(result["status"], "attention")
        self.assertEqual(result["reason"], "native_reconciliation_required")
        self.assertTrue(result["effects_unknown"])
        self.client.request.assert_not_called()

    def test_same_task_cannot_move_receipt_to_another_thread(self):
        self.restore_receipt(thread_id="different-thread")
        result = self.run_dispatch()
        self.assertEqual(result["status"], "attention")
        self.assertEqual(result["reason"], "native_identity_mismatch")
        self.client.request.assert_not_called()

    def test_synthetic_interrupted_without_completed_at_waits_for_real_completion(self):
        self.restore_receipt()
        original = self.request
        marker = "NATIVE_QUEUE_COMPLETED_MARKER"

        def persisted_rollout(method, params):
            if method == "thread/turns/list":
                self.assertEqual(params["itemsView"], "full")
                if self.now < 1:
                    # Foreign readers can synthesize interrupted while the owner
                    # is still running; a user item alone is not a durable end.
                    turn = self.task_turn("interrupted")
                    turn["completedAt"] = None
                    turn["items"] = turn["items"][:1]
                else:
                    turn = self.task_turn("completed", marker)
                return {"data": [turn], "nextCursor": None}
            return original(method, params)

        self.client.request.side_effect = persisted_rollout
        result = self.run_dispatch()
        self.assertEqual(result["status"], "done")
        self.assertEqual(result["turn_status"], "completed")
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(result["report"], marker)
        self.assertEqual(result["turn_id"], "our-turn")
        self.assertEqual(self.record["native_submission"]["state"], "completed")
        self.clock.sleep.assert_called_once_with(1)
        self.assertFalse(self.calls("thread/queue/add"))
        self.assertFalse(self.calls("thread/queue/delete"))
        completions = [call.args[1]["status"] for call in self.emit.call_args_list
                       if call.args[0] == "turn/completed"]
        self.assertEqual(completions, ["completed"])
        self.assertNotIn("interrupted", [snapshot["native_submission"]["state"]
                                         for snapshot in self.snapshots])

    def test_terminal_failure_and_interruption_are_not_reported_as_success(self):
        for terminal, status in (("failed", "failed"), ("interrupted", "cancelled")):
            with self.subTest(terminal=terminal):
                self.restore_receipt()
                self.client.request.side_effect = lambda method, params: (
                    {"data": [self.task_turn(terminal)], "nextCursor": None}
                    if method == "thread/turns/list" else self.request(method, params))
                result = self.run_dispatch()
                self.assertEqual(result["status"], status)
                self.assertEqual(result["turn_status"], terminal)
                self.assertNotEqual(result["exit_code"], 0)
                self.assertFalse(result["effects_unknown"])
                self.assertFalse(self.calls("thread/queue/add"))


class NativeQueueDispatchIntegrationTests(unittest.TestCase):
    def test_agent_progress_only_accepts_fixed_fields(self):
        self.assertEqual(app.progress_fields("MUSE_PROGRESS 2 blocked blocker"),
                         {"seq": 2, "status": "blocked", "topic": "blocker"})
        for text in ("MUSE_PROGRESS 0 blocked blocker", "MUSE_PROGRESS 2 blocked blocker extra",
                     "MUSE_PROGRESS 2 blocked custom", "prefix MUSE_PROGRESS 2 blocked blocker"):
            self.assertIsNone(app.progress_fields(text))

    def test_plain_language_progress_keeps_only_safe_fields(self):
        self.assertEqual(app.progress_fields("第2次卡住：目前等測試回應，下一步核對狀態。"),
                         {"seq": 2, "status": "blocked", "topic": "blocker"})
        for text in ("第0次進度：已完成", "第1次進度：第一行\n第二行", "第1次進度：" + "測" * 201):
            self.assertIsNone(app.progress_fields(text))

    def test_failure_classification_uses_structured_server_evidence(self):
        cases = [
            ("usageLimitExceeded", "quota"),
            ("sessionBudgetExceeded", "task_needs_review"),
            ({"responseStreamDisconnected": {"httpStatusCode": 408}}, "service_transient"),
            ("serverOverloaded", "service_transient"),
            ({"httpConnectionFailed": {"httpStatusCode": 401}}, "auth_or_config"),
            ("sandboxError", "auth_or_config"),
            (None, "unknown"),
        ]
        for info, expected in cases:
            with self.subTest(info=info):
                self.assertEqual(app.failure_class({"codexErrorInfo": info,
                                                   "message": "quota exceeded"}), expected)

    def test_desktop_only_dispatch_never_acquires_writer(self):
        workspace = str(Path.cwd())
        thread = {"id": "desktop-test", "cwd": workspace}
        client = Mock()
        client.request.side_effect = [{}, {"thread": thread}]
        persist = Mock()
        with patch.object(app, "native_queue_dispatch", return_value={"status": "done"}) as native:
            result = app.dispatch(client, workspace, "test", "test prompt", {}, persist,
                                  section=True, selected_thread_id=thread["id"],
                                  submission_id="test.json", desktop_only=True)
        self.assertEqual(result["status"], "done")
        self.assertEqual([c.args[0] for c in client.request.call_args_list],
                         ["initialize", "thread/read"])
        self.assertIs(native.call_args.args[1], thread)
        persist.assert_called_once()

    def test_dispatch_routes_busy_writer_and_unresolved_receipt_without_starting_turn(self):
        for pending_receipt in (False, True):
            with self.subTest(pending_receipt=pending_receipt):
                workspace = str(Path.cwd().resolve())
                metadata = {"id": "original-desktop-thread", "cwd": workspace,
                            "projectId": "native-project", "model": app.MODEL,
                            "reasoningEffort": "low"}
                record = {"thread_id": metadata["id"], "native_project_id": "native-project"}
                if pending_receipt:
                    record["native_submission"] = {
                        "submission_id": "older-task.json", "thread_id": metadata["id"],
                        "client_id": "older-client-id", "state": "attention"}
                before = deepcopy(record)
                client = Mock(spec=["request", "send", "deadline", "cancel_check"])
                client.deadline = app.time.monotonic() + 10
                client.cancel_check = None
                persist, emit, controls = Mock(), Mock(), Mock(return_value=[])
                prompt = "使用原會話的原生佇列"
                native_result = {"status": "done", "thread_id": metadata["id"],
                                 "turn_id": "native-turn", "exit_code": 0}

                def request(method, params):
                    if method == "initialize":
                        self.assertTrue(params["capabilities"]["experimentalApi"])
                        self.assertEqual(params["clientInfo"]["name"], "muse_bridge")
                        return {}
                    if method == "thread/read":
                        self.assertEqual(params, {"threadId": metadata["id"]})
                        return {"thread": metadata}
                    if method == "project/read":
                        self.assertEqual(params, {"projectId": "native-project"})
                        return {"project": {"id": "native-project", "roots": [{"path": workspace}]}}
                    if method == "thread/resume":
                        self.assertEqual(params, {"threadId": metadata["id"], "model": app.MODEL,
                                                 "sandbox": "workspace-write", "approvalPolicy": "never",
                                                 "cwd": workspace})
                        if pending_receipt:
                            # Resume would succeed: unresolved native work must
                            # take precedence over acquiring an available writer.
                            return {}
                        raise app.RPCError(method, {"code": -32600,
                                                  "message": "thread already has an active writer"})
                    self.fail(f"unexpected RPC; native dispatch must not create/start: {method}")

                client.request.side_effect = request
                original_native = app.native_queue_dispatch

                def native_dispatch(*args, **kwargs):
                    if pending_receipt:
                        # Exercise the real receipt gate, which returns before
                        # queue RPCs and must not mutate/replay the older task.
                        return original_native(*args, **kwargs)
                    self.assertEqual(record["thread_id"], metadata["id"])
                    self.assertEqual(record["status"], "ready")
                    persist.assert_called_once_with()
                    return native_result

                with patch.object(app, "native_queue_dispatch", side_effect=native_dispatch) as native:
                    result = app.dispatch(
                        client, workspace, "bridge", prompt, record, persist,
                        effort="low", section=True, selected_thread_id=metadata["id"],
                        writer_wait_seconds=0, submission_id="new-task.json",
                        emit=emit, controls=controls)
                    native.assert_called_once_with(
                        client, metadata, prompt, record, persist, "low", "new-task.json",
                        emit=emit, controls=controls)
                    self.assertIs(native.call_args.args[1], metadata)

                client.send.assert_called_once_with({"method": "initialized", "params": {}})
                methods = [call.args[0] for call in client.request.call_args_list]
                expected = ["initialize", "thread/read", "project/read"]
                if pending_receipt:
                    self.assertEqual(result["status"], "attention")
                    self.assertEqual(result["reason"], "native_reconciliation_required")
                    self.assertTrue(result["effects_unknown"])
                    self.assertEqual(record, before)
                    persist.assert_not_called()
                else:
                    expected.append("thread/resume")
                    self.assertIs(result, native_result)
                self.assertEqual(methods, expected)
                self.assertNotIn("thread/start", methods)
                self.assertNotIn("turn/start", methods)
                self.assertEqual(result["thread_id"], metadata["id"])


if __name__ == "__main__":
    unittest.main()
