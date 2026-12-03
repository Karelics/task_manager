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


import time
import unittest

# Thirdparty
from task_manager_test_utils import SLOW_ACCEPT_DELAY, SLOW_CANCEL_DELAY, TaskManagerTestNode

# Task Manager messages
from task_manager_msgs.msg import TaskStatus


class TestMockServers(TaskManagerTestNode):
    """Smoke tests for the mock action servers that finish a goal in a deliberately unusual way.

    The tests of the pausing bugs rely on these servers, so each one is checked here through the Task Manager to behave
    as named, before anything is built on top of it.
    """

    def _cancel_running_task(self, task_name: str) -> TaskStatus:
        """Starts a long running task of the given name, cancels it by id and returns the status it ended with."""
        goal_handle = self.start_fibonacci_action_task(task_name=task_name, run_time_secs=10, task_id="1")
        self.wait_for_task_start("1")

        self.execute_cancel_task(["1"])

        return goal_handle.get_result().result.task_status

    def test_succeed_on_cancel_server_succeeds_after_a_cancel(self):
        """A server set to succeed on cancel ends the task DONE after a cancel."""
        self.assertEqual(self._cancel_running_task("fibonacci_succeed_on_cancel"), TaskStatus.DONE)

    def test_abort_on_cancel_server_aborts_after_a_cancel(self):
        """A server set to abort on cancel ends the task ERROR after a cancel."""
        self.assertEqual(self._cancel_running_task("fibonacci_abort_on_cancel"), TaskStatus.ERROR)

    def test_slow_cancel_server_takes_its_delay_to_cancel(self):
        """A server with a delayed cancel takes at least that long to cancel the task."""
        start = time.monotonic()

        status = self._cancel_running_task("fibonacci_slow_cancel")

        self.assertEqual(status, TaskStatus.CANCELED)
        self.assertGreaterEqual(time.monotonic() - start, SLOW_CANCEL_DELAY)

    def test_slow_accept_server_takes_its_delay_to_start(self):
        """A server with a delayed accept takes at least that long to start the task."""
        start = time.monotonic()

        goal_handle = self.start_fibonacci_action_task(task_name="fibonacci_slow_accept", run_time_secs=0, task_id="1")
        self.wait_for_task_start("1")

        self.assertGreaterEqual(time.monotonic() - start, SLOW_ACCEPT_DELAY)
        self.assertEqual(goal_handle.get_result().result.task_status, TaskStatus.DONE)

    def test_plain_server_is_not_slow_to_accept_or_cancel(self):
        """Control for the delay tests: a plain server accepts and cancels well within the delays."""
        start = time.monotonic()

        status = self._cancel_running_task("fibonacci")

        self.assertEqual(status, TaskStatus.CANCELED)
        self.assertLess(time.monotonic() - start, min(SLOW_ACCEPT_DELAY, SLOW_CANCEL_DELAY))


if __name__ == "__main__":
    unittest.main()
