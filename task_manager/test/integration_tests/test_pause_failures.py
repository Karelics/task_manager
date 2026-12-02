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


import json
import time
import unittest

# Thirdparty
from task_manager_test_utils import TaskManagerTestNode, parallel_subtask

# Task Manager messages
from task_manager_msgs.action import Mission
from task_manager_msgs.msg import SubtaskGoal, TaskStatus

# pylint: disable=protected-access


class TestPauseFailures(TaskManagerTestNode):
    """Pauses that fail, and what the tasks involved end up as.

    A pause fails when the task does not stop within its cancel timeout. The failure is reported, the task that could
    not be paused ends ERROR, and nothing is left shown as paused because of it.
    """

    # Cancel timeout of the slow-cancel task. The server takes SLOW_CANCEL_DELAY (3 s) to cancel, 1.5 times longer.
    SLOW_CANCEL_TIMEOUT = 2.0

    def _wait_until_slow_server_is_idle(self) -> None:
        """Waits for the slow-cancel server to finish its cancel, so that it does not publish after teardown."""
        slow_server = self.test_tasks_node.fib_slow_cancel
        self.wait_until(
            lambda: not any(goal_handle.is_active for goal_handle in list(slow_server._goal_handles.values())),
            timeout=6.0,
        )

    @unittest.expectedFailure
    def test_b5_pause_of_group_does_not_wait_for_a_task_that_cannot_be_paused_quickly(self):
        """A leaf that takes long to pause does not delay the pause of the other leaves of its group.

        The service leaf is listed first and takes up to its cancel timeout (1.5 s) to settle. The navigation leaf must
        be asked to stop right away anyway.
        """
        self.start_parallel_task(
            [
                SubtaskGoal(task_id="svc", task_name="add_two_ints_non_blocking", task_data='{"a": 3, "b": 0}'),
                SubtaskGoal(task_id="nav", task_name="fibonacci", task_data='{"order": 30}'),
            ],
            task_id="parallel",
        )
        self.wait_for_task_status("svc", TaskStatus.IN_PROGRESS)
        self.wait_for_task_status("nav", TaskStatus.IN_PROGRESS)
        nav_server = self.test_tasks_node.fib_server
        try:
            pause_requested = time.monotonic()
            self.start_pause_task(["parallel"])

            self.wait_until(lambda: nav_server.cancel_request_times, timeout=3.0)
            self.assertLess(nav_server.cancel_request_times[0] - pause_requested, 0.5)
        finally:
            self.execute_cancel_task(["parallel"])
            self.wait_until(
                lambda: self._task_statuses.get("svc") in (TaskStatus.DONE, TaskStatus.CANCELED, TaskStatus.ERROR),
                timeout=5.0,
            )

    @unittest.expectedFailure
    def test_b6_pause_that_times_out_ends_the_task_with_error(self):
        """A pause that does not finish within the cancel timeout is reported as failed and the task ends ERROR.

        The task must not turn into a normal CANCELED once the server finally finishes cancelling.
        """
        self.task_manager_node.known_tasks["fibonacci_slow_cancel"].cancel_timeout = self.SLOW_CANCEL_TIMEOUT
        task = self.start_fibonacci_action_task(task_name="fibonacci_slow_cancel", run_time_secs=30, task_id="1")
        self.wait_for_task_status("1", TaskStatus.IN_PROGRESS)
        try:
            pause_response = self.execute_pause_task(["1"])

            self.assertFalse(json.loads(pause_response.result.task_result)["success"])
            self.assertEqual(self.get_result_within(task, timeout=5.0).task_status, TaskStatus.ERROR)
        finally:
            self._wait_until_slow_server_is_idle()

    @unittest.expectedFailure
    def test_b7_failed_pause_of_a_leaf_ends_its_composites_with_error(self):
        """A pause that fails on one leaf of a group is reported, and the composites above the leaf end ERROR.

        The leaf that could not be paused ends ERROR, so its parallel task and the Mission react to it as to any other
        failed child, at once and not only when the slow server finally finishes cancelling.
        """
        self.task_manager_node.known_tasks["fibonacci_slow_cancel"].cancel_timeout = 1.0
        self.task_manager_node.known_tasks["fibonacci_slow_cancel"].require_finish_on_parallel_cancel = False
        parallel = parallel_subtask(
            "parallel",
            [
                SubtaskGoal(task_id="slow", task_name="fibonacci_slow_cancel", task_data='{"order": 30}'),
                SubtaskGoal(task_id="nav", task_name="fibonacci", task_data='{"order": 30}'),
            ],
        )
        self.start_mission(Mission.Goal(subtasks=[parallel]), task_id="mission")
        self.wait_for_task_status("slow", TaskStatus.IN_PROGRESS)
        self.wait_for_task_status("nav", TaskStatus.IN_PROGRESS)
        try:
            pause_response = self.execute_pause_task(["mission"])

            self.assertFalse(json.loads(pause_response.result.task_result)["success"])
            # Well before the server finishes cancelling, which takes SLOW_CANCEL_DELAY (3 s)
            self.wait_for_task_status("slow", TaskStatus.ERROR, timeout=1.5)
            self.wait_for_task_status("parallel", TaskStatus.ERROR, timeout=1.5)
            self.wait_for_task_status("mission", TaskStatus.ERROR, timeout=1.5)
        finally:
            self.execute_cancel_task(["mission"])
            self._wait_until_slow_server_is_idle()


if __name__ == "__main__":
    unittest.main()
