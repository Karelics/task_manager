#  ------------------------------------------------------------------
#   Copyright 2024 Karelics Oy
#
#   Licensed under the Apache License, Version 2.0 (the "License");
#   you may not use this file except in compliance with the License.
#   You may obtain a copy of the License at
#
#       http://www.apache.org/licenses/LICENSE-2.0
#
#   Unless required by applicable law or agreed to in writing, software
#   distributed under the License is distributed on an "AS IS" BASIS,
#   WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#   See the License for the specific language governing permissions and
#   limitations under the License.
#  ------------------------------------------------------------------

import threading
import time
import unittest
from unittest.mock import Mock, patch

# ROS
from rclpy.node import Node
from rclpy.task import Future

# Thirdparty
from rosbridge_library.internal.message_conversion import extract_values

# ROS messages
from action_msgs.msg import GoalStatus
from action_msgs.srv import CancelGoal
from example_interfaces.action import Fibonacci
from example_interfaces.srv import AddTwoInts

# Task Manager messages
from task_manager_msgs.msg import TaskStatus

# Task Manager
from task_manager.task_client import (
    ActionTaskClient,
    CancelTaskFailedError,
    PauseTaskFailedError,
    ResumeTaskFailedError,
    ServiceTaskClient,
    TaskStartError,
)
from task_manager.task_details import TaskDetails
from task_manager.task_specs import TaskServerType, TaskSpecs

# pylint: disable=protected-access, too-many-public-methods


class TestActionTaskClient(unittest.TestCase):
    """Unit tests for ActionTaskClient.

    Most of the functionality is tested with integration tests
    """

    def setUp(self) -> None:
        self.cb_called = False

    def _done_cb(self, _task_specs, _task_details) -> None:
        self.cb_called = True

    def test_done_cb_normal(self) -> None:
        """Test normal execution of the goal_done_cb."""
        task_client = get_action_task_client("task_1")
        task_client.register_done_callback(self._done_cb)
        result_future = make_result_future(GoalStatus.STATUS_SUCCEEDED, [0, 1])

        task_client._goal_done_cb(result_future)

        self.assertTrue(self.cb_called)
        self.assertEqual(task_client.task_details.status, TaskStatus.DONE)

        # Getting result.sequence produces weird output: "array('i', [0, 1])", while we expect "[0, 1]"
        # Seems to be a known issue https://github.com/ros2/demos/issues/388
        # As a workaround, use extract_values-function to get the result in json format
        result = extract_values(task_client.task_details.result)
        self.assertEqual(result, {"sequence": [0, 1]}, msg=str(task_client.task_details.result))

    def test_done_cb_bad_status(self) -> None:
        """Test goal_done_cb when the goal status is not valid."""
        task_client = get_action_task_client("task_1")
        task_client.register_done_callback(self._done_cb)
        result_future = make_result_future(-1)

        task_client._goal_done_cb(result_future)

        self.assertTrue(self.cb_called)
        self.assertEqual(task_client.task_details.status, TaskStatus.ERROR)

        # Getting result.sequence produces weird output: "array('i', [0, 1])", while we expect "[0, 1]"
        # Seems to be a known issue https://github.com/ros2/demos/issues/388
        # As a workaround, use extract_values-function to get the result in json format
        result = extract_values(task_client.task_details.result)
        self.assertEqual(result, {"sequence": []}, msg=str(task_client.task_details.result))

    def test_cancel_task_no_goal_handle(self):
        """Tests that we do not crash if goal handle does not exist."""
        task_client = get_action_task_client("task_1")
        self.assertRaises(CancelTaskFailedError, task_client.cancel_task)

    def test_request_canceling_no_goal_handle(self):
        """Tests that we do not crash if goal handle does not exist."""
        task_client = get_action_task_client("task_1")
        self.assertRaises(CancelTaskFailedError, task_client.request_canceling)

    @patch("task_manager.task_client.ActionTaskClient._request_canceling")
    def test_cancel_task_no_result_future(self, mock_request_canceling: Mock):
        """Tests that we do not crash if result future does not exist."""
        cases = [
            {"case": "Unknown goal id", "return_code": CancelGoal.Response.ERROR_UNKNOWN_GOAL_ID},
            {"case": "Goal terminated", "return_code": CancelGoal.Response.ERROR_GOAL_TERMINATED},
        ]

        task_client = get_action_task_client("task_1")
        task_client._goal_handle = Mock()
        for case in cases:
            mock_request_canceling.return_value = CancelGoal.Response(return_code=case["return_code"])
            with self.subTest(case["case"]):
                self.assertRaises(CancelTaskFailedError, task_client.cancel_task)

    @patch("task_manager.task_client.ActionTaskClient._request_canceling")
    def test_cancel_task_when_server_no_longer_knows_the_goal(self, mock_request_canceling: Mock):
        """If the server says the goal is unknown or already terminated, the task is considered canceled."""
        return_codes = [CancelGoal.Response.ERROR_UNKNOWN_GOAL_ID, CancelGoal.Response.ERROR_GOAL_TERMINATED]

        for return_code in return_codes:
            with self.subTest(return_code=return_code):
                task_client = get_concat_action_task_client([])
                task_client._goal_handle = Mock(status=GoalStatus.STATUS_EXECUTING)
                task_client._result_future = Future()
                task_client._result_future.add_done_callback(task_client._goal_done_cb)
                done_callback = Mock()
                task_client.register_done_callback(done_callback)
                mock_request_canceling.return_value = CancelGoal.Response(return_code=return_code)

                task_client.cancel_task()

                self.assertEqual(task_client.task_details.status, TaskStatus.CANCELED)
                self.assertEqual(task_client.task_details.result, Fibonacci.Result())
                done_callback.assert_called_once()
                self.assertTrue(task_client.goal_done)

    def test_cancel_task_short_circuits_when_paused(self):
        """Cancelling an already-paused task must finish it directly, without touching the (gone) goal handle."""
        task_client = get_action_task_client("task_1")
        task_client.register_done_callback(self._done_cb)
        task_client._pause_state.paused = True
        task_client.task_details.status = TaskStatus.PAUSED

        task_client.cancel_task()

        self.assertTrue(self.cb_called)
        self.assertEqual(task_client.task_details.status, TaskStatus.CANCELED)
        self.assertTrue(task_client.goal_done)

    def test_request_canceling_short_circuits_when_paused(self):
        """Request_canceling() alone (without going through cancel_task()) must also finish an already-paused task.

        directly - callers like ParallelTask.cancel_async() rely on this to never special-case PAUSED themselves.
        """
        task_client = get_action_task_client("task_1")
        task_client.register_done_callback(self._done_cb)
        task_client._pause_state.paused = True
        task_client.task_details.status = TaskStatus.PAUSED

        task_client.request_canceling()

        self.assertTrue(self.cb_called)
        self.assertEqual(task_client.task_details.status, TaskStatus.CANCELED)
        self.assertTrue(task_client.goal_done)

    @patch.object(ActionTaskClient, "request_canceling")
    def test_cancel_task_does_not_short_circuit_a_composite_forced_into_paused_status(self, mock_request_canceling):
        """A composite task's (Mission/ParallelTaskExecutor) own status can be forced to PAUSED purely for display by
        system_tasks.py's `_sync_composite_statuses()`, without its real goal ever being paused.

        cancel_task() must not trust that display-only status and must still cancel the real, still-live goal.
        """
        task_client = get_action_task_client("task_1")
        task_client.register_done_callback(self._done_cb)
        task_client.task_details.status = TaskStatus.PAUSED  # forced externally, _pause_state.paused was never set
        task_client._goal_handle = Mock(status=GoalStatus.STATUS_EXECUTING)
        task_client._goal_done.set()  # pretend the cancel completed instantly - only the dispatch is under test

        task_client.cancel_task()

        # Took the real cancel path (request_canceling() against the live goal_handle), not the paused shortcut -
        # which would never call request_canceling() and would fire the done callback synchronously instead.
        mock_request_canceling.assert_called_once()
        self.assertFalse(self.cb_called)

    def test_pause_task_no_goal_handle(self):
        """Tests that we do not crash if goal handle does not exist."""
        task_client = get_action_task_client("task_1")
        self.assertRaises(PauseTaskFailedError, task_client.pause_task)

    def test_pause_task_already_paused(self):
        """Tests that pausing an already-paused task raises."""
        task_client = get_action_task_client("task_1")
        task_client.task_details.status = TaskStatus.PAUSED
        task_client._pause_state.paused = True  # the flag pause_task() actually checks, status alone is not enough
        with self.assertRaisesRegex(PauseTaskFailedError, "already paused"):
            task_client.pause_task()

    def _pause_with_goal_finishing_on_its_own(self, goal_status: int) -> ActionTaskClient:
        """Pauses a task whose goal finishes on its own with goal_status before the pause-cancel takes effect."""
        task_client = get_concat_action_task_client(result_concat_fields=[])
        task_client.task_specs.cancel_timeout = 5.0
        task_client.register_done_callback(self._done_cb)
        task_client._goal_handle = Mock()

        def goal_finishes():
            result_future = make_result_future(goal_status, [0, 1])
            task_client._goal_done_cb(result_future)

        start = time.monotonic()
        try:
            with patch.object(task_client, "request_canceling", side_effect=goal_finishes):
                task_client.pause_task()
        finally:
            # Must not wait out the cancel_timeout once the goal has finished.
            self.assertLess(time.monotonic() - start, 1.0)
        return task_client

    def test_pause_task_succeeds_if_goal_finishes_successfully_on_its_own(self):
        """A goal that succeeds before the pause-cancel takes effect counts as a successful pause, like for services.

        The task ends DONE with its real result and done callbacks.
        """
        task_client = self._pause_with_goal_finishing_on_its_own(GoalStatus.STATUS_SUCCEEDED)

        self.assertEqual(task_client.task_details.status, TaskStatus.DONE)
        self.assertTrue(task_client.goal_done)
        self.assertTrue(self.cb_called)
        self.assertFalse(task_client._pause_state.paused)

    def test_pause_task_fails_if_goal_aborts_on_its_own(self):
        """A goal that aborts before the pause-cancel takes effect is a failed pause."""
        with self.assertRaises(PauseTaskFailedError):
            self._pause_with_goal_finishing_on_its_own(GoalStatus.STATUS_ABORTED)
        self.assertTrue(self.cb_called)

    def _pause_task_whose_goal_terminated_before_the_cancel(self, final_status: int) -> ActionTaskClient:
        """Task client for a goal that had already finished on the server when the pause-cancel arrived.

        The cancel response is ERROR_GOAL_TERMINATED, and the goal's real result (with final_status) only reaches the
        client a little later, as happens when the server's execute callback is still running after it finished the
        goal.
        """
        task_client = get_concat_action_task_client(result_concat_fields=[])
        task_client.task_specs.cancel_timeout = 5.0
        task_client.register_done_callback(self._done_cb)

        cancel_response = Future()
        cancel_response.set_result(CancelGoal.Response(return_code=CancelGoal.Response.ERROR_GOAL_TERMINATED))
        task_client._goal_handle = Mock(
            status=GoalStatus.STATUS_EXECUTING, cancel_goal_async=Mock(return_value=cancel_response)
        )
        task_client._result_future = Future()
        task_client._result_future.add_done_callback(task_client._goal_done_cb)

        real_result = Fibonacci.Impl.GetResultService.Response(
            status=final_status, result=Fibonacci.Result(sequence=[0, 1])
        )
        timer = threading.Timer(0.2, task_client._result_future.set_result, args=(real_result,))
        self.addCleanup(timer.cancel)
        timer.start()
        return task_client

    @unittest.expectedFailure
    def test_b11_pause_waits_for_the_real_result_if_the_goal_already_succeeded(self):
        """A cancel response saying the goal had already terminated is not a pause: the real result must not be dropped.

        The goal succeeded before the pause-cancel arrived, so the task ends DONE with that result, like any goal that
        finishes on its own before it can be paused, and is not reported as PAUSED.
        """
        task_client = self._pause_task_whose_goal_terminated_before_the_cancel(GoalStatus.STATUS_SUCCEEDED)

        task_client.pause_task()

        self.assertFalse(task_client._pause_state.paused)
        self.assertTrue(task_client.goal_done)
        self.assertEqual(task_client.task_details.status, TaskStatus.DONE)
        self.assertEqual(extract_values(task_client.task_details.result), {"sequence": [0, 1]})
        self.assertTrue(self.cb_called)

    @unittest.expectedFailure
    def test_b11_pause_fails_if_the_goal_already_aborted(self):
        """Same as above for a goal that had aborted: the pause fails, and the task ends ERROR with its real result."""
        task_client = self._pause_task_whose_goal_terminated_before_the_cancel(GoalStatus.STATUS_ABORTED)

        with self.assertRaises(PauseTaskFailedError):
            task_client.pause_task()

        self.assertFalse(task_client._pause_state.paused)
        self.assertTrue(task_client.goal_done)
        self.assertEqual(task_client.task_details.status, TaskStatus.ERROR)
        self.assertTrue(self.cb_called)

    def test_goal_done_cb_does_not_set_pause_done_without_pause(self):
        """A goal finishing normally, without a pause in progress, must not touch the pause_done event."""
        task_client = get_action_task_client("task_1")
        pause_done = task_client._pause_state.pause_done
        result_future = make_result_future(GoalStatus.STATUS_SUCCEEDED, [0, 1])

        task_client._goal_done_cb(result_future)

        self.assertTrue(task_client.goal_done)
        self.assertFalse(pause_done.is_set())

    def test_pause_captures_partial_result(self):
        """The Result the server attaches to the pause-cancel must be stored, without any "task done" side effects."""
        task_client = get_action_task_client("task_1")
        task_client.register_done_callback(self._done_cb)
        task_client._pause_state.pausing = True
        result_future = make_result_future(GoalStatus.STATUS_CANCELED, [0, 1, 1])

        task_client._goal_done_cb(result_future)

        self.assertTrue(task_client._pause_state.pause_done.is_set())
        self.assertFalse(self.cb_called)
        self.assertFalse(task_client.goal_done)
        self.assertEqual(len(task_client._pause_state.paused_results), 1)
        self.assertEqual(extract_values(task_client._pause_state.paused_results[0]), {"sequence": [0, 1, 1]})

    def test_final_result_merges_paused_segments(self):
        """The final result is the final segment, with the fields listed in result_concat_fields concatenated across the
        paused segments and the final segment in chronological order.

        Without concat fields the paused segments' results are discarded, and a configured field that can't be
        concatenated is skipped without breaking the rest of the result.
        """
        cases = [
            # (name, result_concat_fields, paused segments, final segment, expected sequence)
            ("concatenates", ["sequence"], [[0, 1], [1, 2]], [3, 5], [0, 1, 1, 2, 3, 5]),
            ("no_concat_fields_keeps_final_segment_only", [], [[0, 1]], [3, 5], [3, 5]),
            ("bad_concat_field_is_skipped", ["no_such_field", "sequence"], [[0, 1]], [3, 5], [0, 1, 3, 5]),
        ]
        for name, concat_fields, paused_segments, final_segment, expected_sequence in cases:
            with self.subTest(name):
                task_client = get_concat_action_task_client(result_concat_fields=concat_fields)
                task_client._pause_state.paused_results = [Fibonacci.Result(sequence=seq) for seq in paused_segments]
                result_future = make_result_future(GoalStatus.STATUS_SUCCEEDED, final_segment)

                task_client._goal_done_cb(result_future)

                self.assertEqual(task_client.task_details.status, TaskStatus.DONE)
                self.assertEqual(extract_values(task_client.task_details.result), {"sequence": expected_sequence})

    def test_cancel_while_paused_reports_merged_paused_segments(self):
        """Cancelling a paused task must report the merged partial results instead of an empty Result."""
        task_client = get_concat_action_task_client(result_concat_fields=["sequence"])
        task_client._pause_state.paused = True
        task_client.task_details.status = TaskStatus.PAUSED
        task_client._pause_state.paused_results = [Fibonacci.Result(sequence=[0, 1]), Fibonacci.Result(sequence=[1, 2])]

        task_client.cancel_task()

        self.assertEqual(task_client.task_details.status, TaskStatus.CANCELED)
        self.assertEqual(extract_values(task_client.task_details.result), {"sequence": [0, 1, 1, 2]})

    def test_resume_failure_reports_merged_paused_segments(self):
        """A paused task whose restart fails must still report the merged partial results."""
        task_client = get_concat_action_task_client(result_concat_fields=["sequence"])
        task_client._pause_state.paused = True
        task_client._pause_state.paused_results = [Fibonacci.Result(sequence=[0, 1])]

        with patch.object(ActionTaskClient, "start_task_async", side_effect=TaskStartError("server gone")):
            self.assertRaises(ResumeTaskFailedError, task_client.resume_task)

        self.assertTrue(task_client.goal_done)
        self.assertEqual(extract_values(task_client.task_details.result), {"sequence": [0, 1]})


class TestServiceTaskClient(unittest.TestCase):
    """Unittests for ServiceTaskClient.

    Most of the functionality is tested with integration tests.
    """

    def test_service_success_field(self):
        """Task's service_success_field sets the final task status correctly."""
        test_cases = (
            {"case": "Field set, service reports failure", "field": "success", "success": False, "status": "ERROR"},
            {"case": "Field set, service reports success", "field": "success", "success": True, "status": "DONE"},
            {"case": "No field set, response is ignored", "field": "", "success": False, "status": "DONE"},
        )

        for test in test_cases:
            with self.subTest(test["case"]):
                task_specs = TaskSpecs(
                    task_name="add_two_ints",
                    topic="/add_two_ints",
                    msg_interface=AddTwoInts,
                    task_server_type=TaskServerType.SERVICE,
                    service_success_field=test["field"],
                )
                task_details = TaskDetails(task_id="1", source="CLOUD", status=TaskStatus.IN_PROGRESS)
                task_client = ServiceTaskClient(
                    node=Mock(), task_details=task_details, task_specs=task_specs, service_clients={}
                )
                done_callback = Mock()
                task_client.register_done_callback(done_callback)

                mock_future = Mock()
                mock_future.result.return_value = Mock(success=test["success"])
                task_client._done_callback(future=mock_future)

                self.assertEqual(task_details.status, getattr(TaskStatus, test["status"]))
                done_callback.assert_called_once_with(task_specs, task_details)
                self.assertTrue(task_client.goal_done)

    def test_pause_task_already_finished_succeeds(self):
        """Pausing a service-backed task that has already finished succeeds."""
        task_specs = Mock(cancel_timeout=1.0)
        task_client = ServiceTaskClient(node=Mock(), task_details=Mock(), task_specs=task_specs, service_clients={})
        task_client._goal_done.set()
        self.assertTrue(task_client.pause_task() is None)  # Does not raise and simply returns

    def test_pause_task_raises_if_service_does_not_finish_within_grace_period(self):
        """Pausing waits out cancel_timeout for the service to finish naturally, and only fails if it's still running
        afterwards."""
        task_specs = Mock(cancel_timeout=0.05)
        task_client = ServiceTaskClient(node=Mock(), task_details=Mock(), task_specs=task_specs, service_clients={})
        self.assertRaises(PauseTaskFailedError, task_client.pause_task)

    def test_pause_task_succeeds_if_service_finishes_within_grace_period(self):
        """If the service call finishes naturally while pause_task() is waiting it out, the pause does not raise - it's
        treated as if it succeeded, letting a Mission continue to its next step."""
        task_specs = Mock(cancel_timeout=1.0)
        task_client = ServiceTaskClient(node=Mock(), task_details=Mock(), task_specs=task_specs, service_clients={})
        threading.Timer(0.05, task_client._goal_done.set).start()

        task_client.pause_task()  # Must not raise

    def test_resume_task_is_noop(self):
        """Service-backed tasks are never paused, so resuming one is a no-op."""
        task_client = ServiceTaskClient(node=Mock(), task_details=Mock(), task_specs=Mock(), service_clients={})
        task_client.resume_task()


def get_action_task_client(
    task_name: str,
) -> ActionTaskClient:
    """Initializes and returns a ActionTaskClient with minimal info for testing purposes."""
    task_details = TaskDetails(
        task_id="1",
        source="CLOUD",
        status=TaskStatus.RECEIVED,
    )
    return ActionTaskClient(
        Mock(spec=Node), task_details, task_specs=Mock(task_name=task_name), action_clients={task_name: Mock()}
    )


def make_result_future(status: int, sequence: list[int] | None = None) -> Future:
    """Finished get-result future of a Fibonacci goal, in the form ActionTaskClient._goal_done_cb receives it."""
    result_future = Future(executor=Mock())
    result_future._result = Fibonacci.Impl.GetResultService.Response(
        status=status, result=Fibonacci.Result(sequence=sequence or [])
    )
    return result_future


def get_concat_action_task_client(result_concat_fields) -> ActionTaskClient:
    """ActionTaskClient with a real Fibonacci-backed TaskSpecs, for the paused-segment result concatenation tests."""
    task_details = TaskDetails(
        task_id="1",
        source="CLOUD",
        status=TaskStatus.IN_PROGRESS,
    )
    task_specs = TaskSpecs(
        task_name="fibonacci",
        topic="/fibonacci",
        msg_interface=Fibonacci,
        task_server_type=TaskServerType.ACTION,
        result_concat_fields=result_concat_fields,
    )
    return ActionTaskClient(Mock(spec=Node), task_details, task_specs=task_specs, action_clients={"fibonacci": Mock()})


if __name__ == "__main__":
    unittest.main()
