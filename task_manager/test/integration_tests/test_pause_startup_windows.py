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
from rosbridge_library.internal.message_conversion import extract_values
from task_manager_test_utils import SLOW_ACCEPT_DELAY, TaskManagerTestNode, create_fibonacci_task_goal

# Task Manager messages
from task_manager_msgs.action import ExecuteTask, Mission, PerformInParallel
from task_manager_msgs.msg import SubtaskGoal, TaskStatus


class TestPauseStartupWindows(TaskManagerTestNode):
    """Pause and cancel requests that arrive while a task is still starting.

    The `fibonacci_slow_accept` server takes SLOW_ACCEPT_DELAY to accept a goal, which keeps a task in its start phase
    for that long. Whatever a request does in that phase, a task that is paused or cancelled must not end up running.
    """

    # Time to let the task get into its start phase before the request is sent. The requests are timed, not waited for
    # by status, because a task that is still starting has no status to wait for.
    REQUEST_DELAY = 0.3

    # Time to wait after the request, long enough for a task that is not held back to finish starting
    SETTLE_TIME = SLOW_ACCEPT_DELAY + 0.7

    def _start_parallel(self, subtasks: list[SubtaskGoal], task_id: str):
        goal = PerformInParallel.Goal(subtasks=subtasks)
        return self._start_task(
            ExecuteTask.Goal(
                task_name="system/perform_in_parallel",
                task_id=task_id,
                task_data=json.dumps(extract_values(goal)),
                source="",
            )
        )

    def test_pause_of_mission_while_subtask_is_starting_holds_the_subtask(self):
        """Pausing a Mission while its subtask is starting keeps the subtask from running, and resuming runs it."""
        mission_goal = Mission.Goal(
            subtasks=[
                SubtaskGoal(task_id="sub", task_name="fibonacci_slow_accept", task_data='{"order": 30}'),
                SubtaskGoal(task_id="dock", task_name="fibonacci", task_data='{"order": 30}'),
            ]
        )
        self.start_mission(mission_goal, task_id="mission")
        try:
            time.sleep(self.REQUEST_DELAY)  # Inside the accept window of "sub"

            self.execute_pause_task(["mission"])
            time.sleep(self.SETTLE_TIME)

            self.assertNotEqual(self._task_statuses.get("sub"), TaskStatus.IN_PROGRESS)
            self.assertNotIn("dock", self._task_statuses)

            self.execute_resume_task(["mission"])

            self.wait_for_task_status("sub", TaskStatus.IN_PROGRESS)
        finally:
            self.execute_cancel_task(["mission"])

    def test_pause_of_parallel_task_while_child_is_starting_holds_the_child(self):
        """Pausing a parallel task while one of its children is starting keeps that child from running, and resuming
        runs it."""
        self._start_parallel(
            [
                SubtaskGoal(task_id="fast", task_name="fibonacci", task_data='{"order": 30}'),
                SubtaskGoal(task_id="slow", task_name="fibonacci_slow_accept", task_data='{"order": 30}'),
            ],
            task_id="parallel",
        )
        try:
            time.sleep(self.REQUEST_DELAY)  # Inside the accept window of "slow"

            self.execute_pause_task(["parallel"])
            time.sleep(self.SETTLE_TIME)

            self.assertNotEqual(self._task_statuses.get("slow"), TaskStatus.IN_PROGRESS)

            self.execute_resume_task(["parallel"])

            self.wait_for_task_status("slow", TaskStatus.IN_PROGRESS)
            self.wait_for_task_status("fast", TaskStatus.IN_PROGRESS)
        finally:
            self.execute_cancel_task(["parallel"])

    def test_cancel_of_task_while_it_is_starting_cancels_it(self):
        """Cancelling a task by id while it is starting keeps the task from running."""
        # Do not wait for the response: the cancel must be sent while the task is still starting
        goal = create_fibonacci_task_goal(task_name="fibonacci_slow_accept", run_time_secs=30, task_id="1")
        self.execute_task_client.send_goal_async(goal)
        try:
            time.sleep(self.REQUEST_DELAY)  # Inside the accept window

            self.execute_cancel_task(["1"])
            time.sleep(self.SETTLE_TIME)

            self.assertNotEqual(self._task_statuses.get("1"), TaskStatus.IN_PROGRESS)
        finally:
            self.execute_cancel_task(["1"])


if __name__ == "__main__":
    unittest.main()
