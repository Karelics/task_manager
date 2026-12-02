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


if __name__ == "__main__":
    unittest.main()
