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
from task_manager_test_utils import TaskManagerTestNode, parallel_subtask

# Task Manager messages
from task_manager_msgs.action import Mission
from task_manager_msgs.msg import SubtaskGoal, TaskStatus


class TestPauseConflicts(TaskManagerTestNode):
    """A paused task against tasks that are started or resumed afterwards.

    A task that is paused is not running, so it must not be cancelled or torn down because another task starts.
    """

    @unittest.expectedFailure
    def test_b8_starting_a_parallel_task_does_not_end_a_paused_one(self):
        """A paused parallel task, and the Mission it belongs to, stay paused when another parallel task runs."""
        parallel = parallel_subtask(
            "parallel",
            [
                SubtaskGoal(task_id="a", task_name="fibonacci", task_data='{"order": 30}'),
                SubtaskGoal(task_id="b", task_name="fibonacci_2", task_data='{"order": 30}'),
            ],
        )
        mission = self.start_mission(Mission.Goal(subtasks=[parallel]), task_id="mission")
        self.wait_for_task_status("a", TaskStatus.IN_PROGRESS)
        self.wait_for_task_status("b", TaskStatus.IN_PROGRESS)
        try:
            self.execute_pause_task(["mission"])
            self.wait_for_task_status("mission", TaskStatus.PAUSED)

            other = self.start_parallel_task(
                [SubtaskGoal(task_id="c", task_name="fibonacci", task_data='{"order": 1}')], task_id="other"
            )
            self.assertEqual(self.get_result_within(other, timeout=5.0).task_status, TaskStatus.DONE)
            time.sleep(0.5)  # Let the active tasks topic catch up

            for task_id in ("a", "b", "parallel", "mission"):
                self.assertEqual(self._task_statuses.get(task_id), TaskStatus.PAUSED, task_id)
            self.assertFalse(mission.get_result_async().done())
        finally:
            self.execute_cancel_task(["mission"])

    @unittest.expectedFailure
    def test_b10_resuming_a_task_cancels_a_running_task_of_the_same_type(self):
        """Resuming a paused task cancels a task of the same type that was started while it was paused.

        A task that is not reentrant must not run twice at once, however the second one came to be running.
        """
        self.start_fibonacci_action_task(task_name="fibonacci", run_time_secs=30, task_id="paused")
        self.wait_for_task_status("paused", TaskStatus.IN_PROGRESS)
        try:
            self.execute_pause_task(["paused"])
            self.wait_for_task_status("paused", TaskStatus.PAUSED)
            self.start_fibonacci_action_task(task_name="fibonacci", run_time_secs=30, task_id="started")
            self.wait_for_task_status("started", TaskStatus.IN_PROGRESS)

            self.execute_resume_task(["paused"])

            self.wait_for_task_status("started", TaskStatus.CANCELED, timeout=3.0)
            self.wait_for_task_status("paused", TaskStatus.IN_PROGRESS)
        finally:
            self.execute_cancel_task(["paused", "started"])


if __name__ == "__main__":
    unittest.main()
